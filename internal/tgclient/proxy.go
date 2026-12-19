package tgclient

import (
	"bufio"
	"context"
	"encoding/base64"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"time"

	"github.com/gotd/td/telegram/dcs"

	"tgdigest/internal/config"
)

// Proxy support: Python routed Telegram traffic through Telethon proxy tuples
// with rdns=True — destination DNS resolves at the proxy side. The Go port keeps
// that semantics by sending hostnames (not resolved IPs) in every handshake,
// hand-rolled per scheme so behavior is explicit and testable offline:
//
//   - socks5://  RFC 1928 CONNECT with optional RFC 1929 user/pass auth
//   - socks4://  SOCKS4a-style (hostname after a 0.0.0.x placeholder IP)
//   - http://    CONNECT tunnel with optional Basic auth
//
// Only Telegram connections ever see these dialers (rule 2); llama.cpp calls
// stay direct because the digest layer never touches this package.

const proxyHandshakeTimeout = 30 * time.Second

// plainResolverWith plugs a custom dial function into gotd's DC resolver — the
// seam OptionsFromEnvironment uses for environment proxies, pointed at ours.
func plainResolverWith(dial dcs.DialFunc) dcs.Resolver {
	return dcs.Plain(dcs.PlainOptions{Dial: dial})
}

// dialerForProxy turns a parsed config.Proxy into a dcs.DialFunc. Unknown
// schemes are impossible here (config validation rejects them earlier) but the
// default arm keeps that invariant local and explicit.
func dialerForProxy(p config.Proxy) (dcs.DialFunc, error) {
	switch p.Scheme {
	case "socks5":
		return socks5Dialer(p), nil
	case "socks4":
		return socks4Dialer(p), nil
	case "http":
		return httpConnectDialer(p), nil
	default:
		return nil, &config.ConfigError{Msg: fmt.Sprintf("unsupported proxy scheme %q", p.Scheme)}
	}
}

func proxyAddr(p config.Proxy) string { return net.JoinHostPort(p.Host, strconv.Itoa(p.Port)) }

// cred dereferences an optional proxy credential (*string in config.Proxy).
func cred(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

// dialTCP is the shared first step for every handshake.
func dialTCP(ctx context.Context, p config.Proxy) (net.Conn, error) {
	d := net.Dialer{Timeout: proxyHandshakeTimeout}
	conn, err := d.DialContext(ctx, "tcp", proxyAddr(p))
	if err != nil {
		return nil, fmt.Errorf("proxy %s://%s:%d: dial failed: %w", p.Scheme, p.Host, p.Port, err)
	}
	return conn, nil
}

// handshakeDeadline bounds the whole handshake (bounded by ctx when shorter).
func handshakeDeadline(conn net.Conn, ctx context.Context) {
	d := proxyHandshakeTimeout
	if dl, ok := ctx.Deadline(); ok && dl.Before(time.Now().Add(d)) {
		d = time.Until(dl)
	}
	_ = conn.SetDeadline(time.Now().Add(d)) //nolint:errcheck
}

// clearDeadlines removes the handshake bounds so the returned tunnel lives as
// long as the Telegram connection — a leftover read/write deadline would make
// every later RPC time out after 30s.
func clearDeadlines(conn net.Conn) { _ = conn.SetDeadline(time.Time{}) } //nolint:errcheck

// ---------------------------------------------------------------------------
// SOCKS5 (RFC 1928 + RFC 1929 auth)
// ---------------------------------------------------------------------------

func socks5Dialer(p config.Proxy) dcs.DialFunc {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := dialTCP(ctx, p)
		if err != nil {
			return nil, err
		}
		host, port, err := targetHostPort(addr)
		if err != nil {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: %w", p.Scheme, p.Host, p.Port, err)
		}
		handshakeDeadline(conn, ctx)
		if err := socks5Handshake(conn, p, host, port); err != nil {
			conn.Close() //nolint:errcheck
			return nil, err
		}
		clearDeadlines(conn)
		return conn, nil
	}
}

func socks5Handshake(conn net.Conn, p config.Proxy, host string, port int) error {
	errf := func(format string, args ...any) error {
		return fmt.Errorf("proxy %s://%s:%d: "+format, append([]any{p.Scheme, p.Host, p.Port}, args...)...)
	}

	// Greeting: offer NO-AUTH always, USER/PASS only when credentials exist.
	user, pass := cred(p.User), cred(p.Pass)
	methods := []byte{0x00}
	if user != "" || pass != "" {
		methods = append(methods, 0x02)
	}
	greeting := append([]byte{0x05, byte(len(methods))}, methods...)
	if _, err := conn.Write(greeting); err != nil {
		return errf("socks5 greeting: %w", err)
	}
	var chose [2]byte
	if _, err := io.ReadFull(conn, chose[:]); err != nil {
		return errf("socks5 greeting reply: %w", err)
	}
	if chose[0] != 0x05 {
		return errf("unexpected socks version %d in reply", chose[0])
	}
	switch chose[1] {
	case 0x00: // no auth needed
	case 0x02: // username/password (RFC 1929)
		auth := []byte{0x01, byte(len(user))}
		auth = append(auth, user...)
		auth = append(auth, byte(len(pass)))
		auth = append(auth, pass...)
		if _, err := conn.Write(auth); err != nil {
			return errf("socks5 auth: %w", err)
		}
		var status [2]byte
		if _, err := io.ReadFull(conn, status[:]); err != nil {
			return errf("socks5 auth reply: %w", err)
		}
		if status[1] != 0x00 {
			return errf("authentication failed (code %d)", status[1])
		}
	default:
		return errf("server rejected all auth methods (offered %d)", chose[1])
	}

	// CONNECT request. rdns semantics: hostnames go over the wire as ATYP=DOMAIN;
	// IP literals use their native ATYP so strict proxies accept either form.
	req := []byte{0x05, 0x01, 0x00}
	if ip := net.ParseIP(host); ip != nil {
		if v4 := ip.To4(); v4 != nil && !strings.Contains(host, ":") {
			req = append(req, 0x01, v4[0], v4[1], v4[2], v4[3])
		} else {
			req = append(req, 0x04)
			req = append(req, ip.To16()...) // full 16 bytes for IPv6 targets
		}
	} else {
		if len(host) > 255 {
			return errf("hostname too long for socks5 (%d bytes)", len(host))
		}
		req = append(req, 0x03, byte(len(host)))
		req = append(req, host...)
	}
	req = append(req, byte(port>>8), byte(port&0xff))

	if _, err := conn.Write(req); err != nil {
		return errf("socks5 connect: %w", err)
	}
	var head [4]byte
	if _, err := io.ReadFull(conn, head[:]); err != nil {
		return errf("socks5 connect reply: %w", err)
	}
	if head[1] != 0x00 {
		return errf("connect refused (code %d — %s)", head[1], socks5ReplyText(head[1]))
	}
	// Skip the bound address the proxy reports (ATYP-sized).
	var skip []byte
	switch head[3] {
	case 0x01:
		skip = make([]byte, 4+2)
	case 0x03:
		var l [1]byte
		if _, err := io.ReadFull(conn, l[:]); err != nil {
			return errf("socks5 connect reply body: %w", err)
		}
		skip = make([]byte, int(l[0])+2)
	case 0x04:
		skip = make([]byte, 16+2)
	default:
		return errf("connect reply has unknown address type %d", head[3])
	}
	if _, err := io.ReadFull(conn, skip); err != nil {
		return errf("socks5 connect reply body: %w", err)
	}
	return nil
}

func socks5ReplyText(code byte) string {
	switch code {
	case 0x01:
		return "general failure"
	case 0x02:
		return "connection not allowed by ruleset"
	case 0x03:
		return "network unreachable"
	case 0x04:
		return "host unreachable"
	case 0x05:
		return "connection refused"
	case 0x06:
		return "TTL expired"
	case 0x07:
		return "command not supported"
	case 0x08:
		return "address type not supported"
	default:
		return "unspecified error"
	}
}

// ---------------------------------------------------------------------------
// SOCKS4 / 4a (hostname in the RDNDS form — proxy-side DNS, matching rdns=True)
// ---------------------------------------------------------------------------

func socks4Dialer(p config.Proxy) dcs.DialFunc {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := dialTCP(ctx, p)
		if err != nil {
			return nil, err
		}
		host, port, err := targetHostPort(addr)
		if err != nil {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: %w", p.Scheme, p.Host, p.Port, err)
		}
		handshakeDeadline(conn, ctx)
		if err := socks4Handshake(conn, p, host, port); err != nil {
			conn.Close() //nolint:errcheck
			return nil, err
		}
		clearDeadlines(conn)
		return conn, nil
	}
}

func socks4Handshake(conn net.Conn, p config.Proxy, host string, port int) error {
	errf := func(format string, args ...any) error {
		return fmt.Errorf("proxy %s://%s:%d: "+format, append([]any{p.Scheme, p.Host, p.Port}, args...)...)
	}

	// Canonical SOCKS4/4a layout — verified byte-for-byte against python-socks,
	// the library Telethon used: VER CD DSTPORT(2) DSTIP(4) [USERID NUL] [hostname NUL].
	req := []byte{0x04, 0x01} // VER=4, CD=CONNECT
	req = append(req, byte(port>>8), byte(port&0xff))

	byHost := false
	if ip := net.ParseIP(host); ip != nil {
		v4 := ip.To4()
		if v4 == nil {
			return errf("socks4 cannot carry IPv6 target %q", host)
		}
		req = append(req, v4[0], v4[1], v4[2], v4[3]) // native IPv4 form
	} else {
		// SOCKS4a trick: 0.0.0.x with x != 0 tells the proxy to resolve the
		// hostname itself — rdns semantics, matching Telethon's rdns=True.
		req = append(req, 0x00, 0x00, 0x00, 0x01)
		byHost = true
	}

	if user := cred(p.User); user != "" {
		req = append(req, []byte(user)...) // SOCKS4 has no password slot
	}
	req = append(req, 0x00) // USERID is always NUL-terminated (empty when anonymous)
	if byHost {
		req = append(req, []byte(host)...)
		req = append(req, 0x00) // NUL-terminated hostname
	}

	if _, err := conn.Write(req); err != nil {
		return errf("socks4 request: %w", err)
	}
	var reply [8]byte
	if _, err := io.ReadFull(conn, reply[:]); err != nil {
		return errf("socks4 reply: %w", err)
	}
	if reply[0] != 0x00 {
		return errf("unexpected socks version %d in reply", reply[0])
	}
	switch reply[1] {
	case 0x5A: // 90: request granted
		return nil
	case 0x5B: // 91: rejected
		return errf("connection refused")
	case 0x5C: // 92
		return errf("connection failed (identd or client mismatch)")
	case 0x5D: // 93
		return errf("rejected (no identd)")
	default:
		return errf("reply code %d", reply[1])
	}
}

// ---------------------------------------------------------------------------
// HTTP CONNECT tunnel (Basic auth optional)
// ---------------------------------------------------------------------------

func httpConnectDialer(p config.Proxy) dcs.DialFunc {
	return func(ctx context.Context, network, addr string) (net.Conn, error) {
		conn, err := dialTCP(ctx, p)
		if err != nil {
			return nil, err
		}
		if _, _, err := targetHostPort(addr); err != nil {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: %w", p.Scheme, p.Host, p.Port, err)
		}
		handshakeDeadline(conn, ctx)

		var sb strings.Builder
		sb.WriteString("CONNECT " + addr + " HTTP/1.1\r\n")
		sb.WriteString("Host: " + addr + "\r\n")
		if user, pass := cred(p.User), cred(p.Pass); user != "" || pass != "" {
			sb.WriteString("Proxy-Authorization: Basic " + base64.StdEncoding.EncodeToString([]byte(user+":"+pass)) + "\r\n")
		}
		sb.WriteString("\r\n")
		if _, err := conn.Write([]byte(sb.String())); err != nil {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: connect request: %w", p.Scheme, p.Host, p.Port, err)
		}

		br := bufio.NewReader(conn)
		line, err := br.ReadString('\n')
		if err != nil {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: connect reply: %w", p.Scheme, p.Host, p.Port, err)
		}

		parts := strings.SplitN(strings.TrimRight(line, "\r\n"), " ", 3)
		if len(parts) < 2 {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: malformed connect reply %q", p.Scheme, p.Host, p.Port, line)
		}
		code, convErr := strconv.Atoi(parts[1])
		if convErr != nil {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: malformed status in connect reply %q", p.Scheme, p.Host, p.Port, line)
		}
		// Drain remaining headers so the tunnel starts clean.
		for {
			h, herr := br.ReadString('\n')
			if herr != nil || h == "\r\n" || h == "\n" {
				break
			}
		}
		if code != 200 {
			conn.Close() //nolint:errcheck
			return nil, fmt.Errorf("proxy %s://%s:%d: connect refused with HTTP %d", p.Scheme, p.Host, p.Port, code)
		}
		clearDeadlines(conn)
		// Return the connection through the SAME bufio.Reader: TCP coalescing can
		// deliver MTProto bytes in the same segment as the 200 response headers, and
		// a raw-conn return would drop whatever br already buffered. Everything else
		// (Write/Close/SetDeadline) delegates to the embedded net.Conn.
		return &tunnelConn{Conn: conn, r: br}, nil
	}
}

// tunnelConn preserves bufio-buffered bytes across the handshake boundary.
type tunnelConn struct {
	net.Conn
	r *bufio.Reader
}

func (t *tunnelConn) Read(p []byte) (int, error) { return t.r.Read(p) }

// ---------------------------------------------------------------------------
// shared helpers
// ---------------------------------------------------------------------------

// targetHostPort validates and splits a dial target "host:port" (bracketed
// IPv6 accepted). Returns host with brackets stripped and the numeric port.
func targetHostPort(addr string) (string, int, error) {
	host, portStr, err := net.SplitHostPort(addr)
	if err != nil {
		return "", 0, fmt.Errorf("bad target address %q: %w", addr, err)
	}
	port, perr := strconv.Atoi(portStr)
	if perr != nil || port <= 0 || port > 65535 || host == "" {
		return "", 0, fmt.Errorf("bad target address %q (want host:port with numeric port)", addr)
	}
	return strings.TrimSuffix(strings.TrimPrefix(host, "["), "]"), port, nil
}
