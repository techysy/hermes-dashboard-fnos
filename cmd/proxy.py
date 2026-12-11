#!/usr/bin/env python3
"""Hermes Agent 目标仪表盘代理 (原生 socket 版).

监听本机固定 TCP 端口 (默认 9120), 把 HTTP/WebSocket 请求反向代理到
配置的目标 agent 仪表盘 (默认 127.0.0.1:9119, 可经设置改为任意 IP:端口).

用原生 socket 实现, 避免 http.server / http.client 的缓冲问题,
保证 WebSocket 升级后 (101) 能干净地双向透传原始字节 (不丢帧, 不 1006).
"""
import os
import socket
import threading


LISTEN_PORT = int(os.environ.get("HERMES_LISTEN_PORT", "9120"))


def _resolve_conf_dir():
    """多级兜底定位 dashboard.conf 所在目录, 不依赖单一 env.

    优先级:
      1. HERMES_CONF_DIR env (显式指定)
      2. TRIM_PKGVAR env (fnOS 注入的数据目录) → <data>/dashboard.conf
      3. 常见 fnOS 数据目录 (/volX/@appdata/<App>)
      4. 当前工作目录
      5. 默认 /tmp/hermes (最后兜底)
    """
    app_name = os.environ.get("TRIM_APPNAME", "")
    candidates = []
    env_dir = os.environ.get("HERMES_CONF_DIR", "").strip()
    if env_dir:
        candidates.append(env_dir)
    pkgvar = os.environ.get("TRIM_PKGVAR", "").strip()
    if pkgvar:
        candidates.append(pkgvar)
    if app_name:
        import glob
        for vol in glob.glob("/vol*/@appdata/" + app_name):
            candidates.append(vol)
        candidates.append(f"/vol1/@appdata/{app_name}")
        candidates.append(f"/vol4/@appdata/{app_name}")
    candidates.append(os.getcwd())
    candidates.append("/tmp/hermes")

    for cand in candidates:
        conf = os.path.join(cand, "dashboard.conf")
        if os.path.isfile(conf):
            return cand
    # 无现有配置文件: 取第一个存在目录的候选, 让后续可写
    for cand in candidates:
        if cand and os.path.isdir(cand):
            return cand
    return "/tmp/hermes"


CONF_DIR = _resolve_conf_dir()
_CONF_FILE = os.path.join(CONF_DIR, "dashboard.conf")


def _load_target():
    """从 dashboard.conf 读目标 IP:PORT, 默认 127.0.0.1:9119."""
    ip, port = "127.0.0.1", 9119
    try:
        with open(_CONF_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("TARGET_IP="):
                    v = line.split("=", 1)[1].strip()
                    if v:
                        ip = v
                elif line.startswith("TARGET_PORT="):
                    v = line.split("=", 1)[1].strip()
                    if v.isdigit():
                        port = int(v)
    except OSError:
        print(
            f"[proxy] WARN: cannot read config {_CONF_FILE}; using default 127.0.0.1:9119",
            flush=True,
        )
    return (ip, port)


def _recv_until(sock, marker):
    """从 socket 读取直到遇到 marker (如 b'\\r\\n\\r\\n'), 返回读取的所有字节."""
    data = b""
    while marker not in data:
        chunk = sock.recv(65536)
        if not chunk:
            break
        data += chunk
    return data


def _recv_exact(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            break
        data += chunk
    return data


def _relay(sock_a, sock_b):
    """双向透传原始字节流 (WebSocket 已升级后)."""
    def pump(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except Exception:
            pass
        finally:
            # 关闭对端写 + 双方 socket, 避免 fd/连接泄漏 (长期运行 fd 耗尽会拒绝新连接)
            try:
                dst.shutdown(socket.SHUT_WR)
            except Exception:
                pass
            try:
                src.close()
            except Exception:
                pass
    t1 = threading.Thread(target=pump, args=(sock_a, sock_b), daemon=True)
    t2 = threading.Thread(target=pump, args=(sock_b, sock_a), daemon=True)
    t1.start(); t2.start()
    t1.join(); t2.join()
    # 两个 pump 都结束 (连接已关闭), 确保双方 socket 关闭
    for s in (sock_a, sock_b):
        try:
            s.close()
        except Exception:
            pass


def _strip_url_prefix(head, prefix):
    """从请求行里剥掉网关路径前缀 (只动路径, 不动 headers).

    "GET /app/HermesAgent/api/profiles HTTP/1.1" + prefix "/app/HermesAgent"
    → "GET /api/profiles HTTP/1.1"。前缀不匹配时原样返回。
    """
    if not prefix:
        return head
    head_no_end = head[:-4]
    first, sep, rest = head_no_end.partition(b"\r\n")
    parts = first.split(b" ", 2)
    if len(parts) < 2:
        return head
    method, path, version = parts[0], parts[1], parts[2]
    if not path.startswith(prefix.encode()):
        return head
    stripped = path[len(prefix):]
    if stripped and not stripped.startswith(b"/"):
        # 前缀只是路径的一部分 (如 /app/HermesAgentFoo) → 不剥
        return head
    if not stripped:
        stripped = b"/"
    new_first = b" ".join([method, stripped, version])
    return new_first + sep + rest + b"\r\n\r\n"


def _apply_url_prefix(head, prefix):
    """剥掉请求路径上的网关前缀.

    目标侧 (Hermes) 的路由全部按无前缀路径注册 (/api/..., /login, /assets/...),
    且它没有剥前缀的中间件 —— 所以这里统一把前缀去掉, 目标侧就工作在自己的
    根路径上。配合 X-Forwarded-Prefix 头, 目标侧注入的 __HERMES_BASE_PATH__
    会带上挂载前缀, 前端拼出的资源与 API 路径也就带上了前缀。
    """
    if not prefix:
        return head
    return _strip_url_prefix(head, prefix)


def _relax_frame_ancestors(rhead):
    """把响应头里 CSP 的 frame-ancestors 'none' 改成 'self'.

    目标侧 (Hermes) 给 Webapp 页面写死了 frame-ancestors 'none', 表示不允许被
    任何页面嵌套 —— 而 fnOS 桌面窗口正是用 iframe 打开应用, 结果窗口空白。
    改成 'self' 后只允许同源嵌套 (浏览器把 fnOS 桌面与本应用视为同源)。
    """
    if b"frame-ancestors" not in rhead:
        return rhead
    try:
        text = rhead.decode("latin-1")
    except Exception:
        return rhead
    if "frame-ancestors 'none'" not in text:
        return rhead
    text = text.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
    return text.encode("latin-1")


def _handle(conn, url_prefix=""):
    """处理单个客户端连接 (HTTP 或 WebSocket).

    url_prefix: fnOS 统一网关把应用挂在 /app/<App>/ 下, 请求路径带该前缀。
    目标侧 (Hermes) 的路由全按无前缀路径注册, 且没有剥前缀的中间件 ——
    所以转发时统一把前缀去掉, 目标侧就工作在自己的根路径上。
    """
    backend = _load_target()
    backend_sock = None
    try:
        conn.settimeout(30)
        # 1. 读取客户端请求头 (含请求行 + headers)
        req_head = _recv_until(conn, b"\r\n\r\n")
        if not req_head:
            return
        head_end = req_head.index(b"\r\n\r\n") + 4
        head = req_head[:head_end]
        body_buf = req_head[head_end:]  # 请求头后可能已带了部分 body

        # 1.5 按目标侧路由分层处理网关前缀 (API 剥前缀, 页面/资源保留)
        if url_prefix:
            head = _apply_url_prefix(head, url_prefix)

        # 2. 解析 Content-Length, 读满 body
        content_length = 0
        for line in head.split(b"\r\n"):
            low = line.lower()
            if low.startswith(b"content-length:"):
                try:
                    content_length = int(line.split(b":", 1)[1].strip())
                except ValueError:
                    content_length = 0
        body = body_buf
        if len(body) < content_length:
            body += _recv_exact(conn, content_length - len(body))
        body = body[:content_length]

        # 3. 连接后端
        backend_sock = socket.create_connection(backend, timeout=30)
        # 重写 Host 头为目标 (规避目标侧域名校验)
        # 同时重写 Origin: 目标侧 (Hermes) 会校验写操作的来源必须等于它自身的 origin。
        # 浏览器发的是本代理的 origin (如 http://192.168.31.101:9120), 而目标侧按
        # 重写后的 Host 算出自己的 origin, 两者不等 → 目标侧拒绝所有 cookie 写操作
        # (403 "Cookie-authenticated writes must come from the Webapp's own origin")。
        # 代理在这里把 Origin 改写成目标自身的 origin, 让目标侧认下这次写操作。
        # head 已含结尾 \r\n\r\n, 去掉后再按行处理, 避免重复空行导致 400
        head_no_end = head[:-4]  # 去掉结尾的 \r\n\r\n
        lines = head_no_end.split(b"\r\n")
        out_lines = []
        host_written = False
        backend_origin = f"http://{backend[0]}:{backend[1]}"
        for line in lines:
            if line.lower().startswith(b"host:"):
                out_lines.append(f"Host: {backend[0]}:{backend[1]}".encode())
                host_written = True
            elif line.lower().startswith(b"origin:"):
                # 只改写 http/https 的具体来源, "null" 等一律保留原样
                value = line.split(b":", 1)[1].strip().lower()
                if value.startswith(b"http://") or value.startswith(b"https://"):
                    out_lines.append(f"Origin: {backend_origin}".encode())
                else:
                    out_lines.append(line)
            elif line.lower().startswith(b"connection:"):
                # 保留 (WS 升级需要)
                out_lines.append(line)
            else:
                out_lines.append(line)
        if url_prefix:
            # 路径已剥掉前缀, 但要告诉目标侧挂载点在哪: 它据此给页面注入
            # __HERMES_BASE_PATH__, 前端拼出的资源/API 路径就带上挂载前缀,
            # 浏览器请求 /app/<App>/assets/... 才会落到本应用而不是 fnOS 自己的 /assets/
            out_lines.append(f"X-Forwarded-Prefix: {url_prefix}".encode())
        if not host_written:
            out_lines.append(f"Host: {backend[0]}:{backend[1]}".encode())
        # 重新拼请求 (头 + 单个 \r\n\r\n + body)
        request = b"\r\n".join(out_lines) + b"\r\n\r\n" + body
        backend_sock.sendall(request)

        # 4. 读取后端响应头
        resp_head = _recv_until(backend_sock, b"\r\n\r\n")
        if not resp_head:
            return
        r_end = resp_head.index(b"\r\n\r\n") + 4
        rhead = resp_head[:r_end]
        resp_body_buf = resp_head[r_end:]

        # 4.5 改写 CSP 的 frame-ancestors: 目标侧硬编码 'none', 会让页面拒绝被
        # iframe 嵌套 (fnOS 桌面窗口就是 iframe) → 窗口一片空白。改为允许同源嵌套。
        rhead = _relax_frame_ancestors(rhead)

        # 5. 判断是否 WebSocket 升级
        status_line = rhead.split(b"\r\n", 1)[0]
        is_ws = b"101" in status_line and b"websocket" in rhead.lower()

        # 6. 转发响应头给客户端
        conn.sendall(rhead)

        # 7. 后续处理
        if is_ws:
            # WebSocket: 双向透传, 把后端 socket 已缓冲的数据先转发
            if resp_body_buf:
                conn.sendall(resp_body_buf)
            _relay(conn, backend_sock)
        else:
            # 普通 HTTP: 根据 Content-Length 或 chunked 读 body 转发
            transfer_encoding = b""
            content_length = -1
            for line in rhead.split(b"\r\n"):
                low = line.lower()
                if low.startswith(b"transfer-encoding:"):
                    transfer_encoding = line.split(b":", 1)[1].strip().lower()
                elif low.startswith(b"content-length:"):
                    try:
                        content_length = int(line.split(b":", 1)[1].strip())
                    except ValueError:
                        content_length = -1
            if b"chunked" in transfer_encoding:
                # 透传 chunked body (原样转发, 直到 0 chunk)
                if resp_body_buf:
                    backend_sock.sendall(b"")  # no-op
                    conn.sendall(resp_body_buf)  # 可能截断, 交给 _relay 处理剩余
                # 但 body_buf 只是部分, 需要继续读: 用 _relay 单向
                _relay_send(backend_sock, conn)
            elif content_length >= 0:
                # 固定长度 body
                out = resp_body_buf
                if len(out) < content_length:
                    out += _recv_exact(backend_sock, content_length - len(out))
                out = out[:content_length]
                conn.sendall(out)
                backend_sock.close()
                conn.close()
            else:
                # 无 body (或未知): 透传剩余
                if resp_body_buf:
                    conn.sendall(resp_body_buf)
                _relay_send(backend_sock, conn)
    except Exception as e:
        import sys
        print(f"[proxy err] {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        try:
            conn.close()
        except Exception:
            pass
        if backend_sock:
            try:
                backend_sock.close()
            except Exception:
                pass


def _relay_send(src, dst):
    """单向透传 src -> dst 直到 EOF."""
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:
            pass
        try:
            src.close()
        except Exception:
            pass


def _bind_listen():
    """绑定监听端口; 开机阶段端口可能被异常重启残留的旧 proxy 短暂占用, 带退避重试.
    最终绑定失败视为致命错误非 0 退出, 交给 cmd/main 的健康检查重启重试,
    避免"进程活着但端口没绑"的僵尸状态骗过 pid 判活."""
    import time
    last_err = None
    for attempt in range(4):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind(("0.0.0.0", LISTEN_PORT))
            server.listen(128)
            return server
        except OSError as e:
            last_err = e
            server.close()
            print(f"[proxy] bind :{LISTEN_PORT} failed (attempt {attempt + 1}/4): {e}", flush=True)
            time.sleep(1 + attempt)
    print(f"[proxy] FATAL: cannot bind :{LISTEN_PORT}: {last_err}", flush=True)
    raise SystemExit(1)


def _resolve_sock_path():
    """定位 fnOS 统一网关 app.sock 路径.

    优先级:
      1. HERMES_SOCK_PATH env (显式指定)
      2. /var/apps/<App>/target/app.sock (fnOS 网关约定, target 软链指向 @appcenter)
      3. <CONF_DIR>/app.sock (数据目录兜底)
    返回 None 表示不启用 Unix socket 监听.
    """
    env_sock = os.environ.get("HERMES_SOCK_PATH", "").strip()
    if env_sock:
        return env_sock
    app_name = os.environ.get("TRIM_APPNAME", "")
    if app_name:
        cand = f"/var/apps/{app_name}/target/app.sock"
        if os.path.isdir(os.path.dirname(cand)):
            return cand
    return os.path.join(CONF_DIR, "app.sock")


def _accept_loop(server, url_prefix=""):
    """持续 accept 并交给 _handle (每连接一线程).

    url_prefix: 仅 Unix socket (网关) 入口需要带上挂载前缀; TCP 入口直连, 不带。
    """
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            break
        threading.Thread(target=_handle, args=(conn, url_prefix), daemon=True).start()


def _resolve_url_prefix():
    """网关挂载路径前缀 (如 /app/HermesAgent), 用于剥掉后再转发给目标.

    从 HERMES_URL_PREFIX env 取; 未设置时按应用名推算 /app/<App>。
    """
    env_prefix = os.environ.get("HERMES_URL_PREFIX", "").strip()
    if env_prefix:
        return env_prefix.rstrip("/")
    app_name = os.environ.get("TRIM_APPNAME", "")
    if app_name:
        return f"/app/{app_name}"
    return ""


def main():
    servers = []

    # 1) TCP 监听 (旧入口: 独立 URL 直连 :9120, 保持兼容)
    tcp = _bind_listen()
    servers.append((tcp, f"0.0.0.0:{LISTEN_PORT}", ""))

    # 2) Unix socket 监听 (fnOS 统一网关 /app/HermesAgent -> app.sock)
    sock_path = _resolve_sock_path()
    url_prefix = _resolve_url_prefix()
    unix_ok = False
    if sock_path:
        try:
            if os.path.exists(sock_path):
                os.unlink(sock_path)
            us = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            us.bind(sock_path)
            us.listen(128)
            # 网关 (root/nginx) 需可连: 0660 + 组
            try:
                os.chmod(sock_path, 0o660)
            except OSError:
                pass
            # 网关挂载在 /app/<App>/ 下, 转发给目标前剥掉该前缀
            servers.append((us, sock_path, url_prefix))
            unix_ok = True
        except OSError as e:
            print(f"[proxy] WARN: cannot bind unix socket {sock_path}: {e}", flush=True)

    ip, port = _load_target()
    print(
        f"hermes agent proxy: 0.0.0.0:{LISTEN_PORT}"
        + (f" + unix:{sock_path} (prefix {url_prefix})" if unix_ok else " (unix socket disabled)")
        + f" -> {ip}:{port} (conf={_CONF_FILE}) (native socket)",
        flush=True,
    )

    # 每个监听各起一个 accept 线程
    threads = []
    for srv, label, prefix in servers:
        t = threading.Thread(target=_accept_loop, args=(srv, prefix), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
