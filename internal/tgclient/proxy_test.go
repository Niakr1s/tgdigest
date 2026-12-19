package tgclient

import (
	"context"
	"encoding/base64"
	"io"
	"net"
	"strconv"
	"strings"
	"testing"
	"time"

	"tgdigest/internal/config"
)

func sref(s string) *string { return &s }

// listenProxy starts a listener whose accepted conns are handed to serve; it
// returns host/port for building config.Proxy values.
func listenProxy(t *testing.T, serve func(conn net.Conn)) (string, int) {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return // listener closed at cleanup
			}
			go serve(conn)
		}
	}()
	host, portStr, _ := net.SplitHostPort(ln.Addr().String())
	port, _ := strconv.Atoi(portStr)
	return host, port
}

// readN reads exactly n bytes or fails the test.
func readN(t *testing.T, conn net.Conn, n int) []byte {
	t.Helper()
	buf := make([]byte, n)
	if _, err := io.ReadFull(conn, buf); err != nil {
		t.Fatalf("read %d bytes: %v", n, err)
	}
	return buf
}

func TestDialerForProxyUnknownScheme(t *testing.T) {
	if _, err := dialerForProxy(config.Proxy{Scheme: "ftp", Host: "h", Port: 21}); err == nil || !config.IsConfigError(err) {
		t.Errorf("unknown scheme = %v, want ConfigError", err)
	}
}

// ---------------------------------------------------------------------------
// SOCKS5
// ---------------------------------------------------------------------------

func TestSocks5WireContract(t *testing.T) {
	type cap struct{ greeting, request []byte }
	var got cap
	done := make(chan struct{}, 1)

	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		head := readN(t, conn, 2) // VER, NMETHODS
		greet := append(head, readN(t, conn, int(head[1]))...)
		conn.Write([]byte{0x05, 0x00}) // select NO-AUTH

		reqHead := readN(t, conn, 4) // VER CMD RSV ATYP
		lenByte := readN(t, conn, 1) // domain length (rdns: hostname on the wire)
		domain := readN(t, conn, int(lenByte[0]))
		reqPort := readN(t, conn, 2)
		request := append(reqHead, lenByte...)
		request = append(request, domain...)
		request = append(request, reqPort...)
		got = cap{greeting: greet, request: request}
		close(done)

		conn.Write([]byte{0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1, 0x19, 0x99}) // success + bound addr
		io.Copy(conn, conn)                                                  // echo tunnel
	})

	dial := socks5Dialer(config.Proxy{Scheme: "socks5", Host: host, Port: port})
	conn, err := dial(context.Background(), "tcp", "example.org:443")
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	<-done

	if got.greeting[0] != 0x05 || len(got.greeting) != 3 || got.greeting[2] != 0x00 {
		t.Errorf("greeting = %v, want [05 01 00]", got.greeting)
	}
	want := []byte{0x05, 0x01, 0x00, 0x03, byte(len("example.org"))}
	want = append(want, "example.org"...)
	want = append(want, 0x01, 0xbb) // port 443 big-endian
	if string(got.request) != string(want) {
		t.Errorf("request = %v, want %v", got.request, want)
	}

	// Tunnel works end-to-end and handshake deadlines were cleared (a leftover
	// 30s deadline would still pass this fast echo — but a write after clear is
	// the observable contract; failure here means deadlining leaked).
	if _, err := conn.Write([]byte("ping")); err != nil {
		t.Fatalf("tunnel write: %v", err)
	}
	if buf := readN(t, conn, 4); string(buf) != "ping" {
		t.Errorf("tunnel echo = %q", buf)
	}
}

// readFieldNUL reads one NUL-terminated field and returns it including the NUL.
func readFieldNUL(t *testing.T, conn net.Conn) []byte {
	t.Helper()
	var out []byte
	b := make([]byte, 1)
	for len(out) < 300 {
		if _, err := conn.Read(b); err != nil {
			t.Fatalf("read NUL-terminated field: %v", err)
		}
		out = append(out, b[0])
		if b[0] == 0 {
			return out
		}
	}
	t.Fatal("NUL-terminated field too long")
	return nil
}

func TestSocks5AuthSubnegotiation(t *testing.T) {
	var authMsg []byte
	done := make(chan struct{}, 1)

	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		head := readN(t, conn, 2)
		readN(t, conn, int(head[1]))
		conn.Write([]byte{0x05, 0x02}) // require USER/PASS

		// RFC 1929 subnegotiation: VER ULEN UNAME PLEN PASS — lengths interleave
		// with the strings; there is no combined header.
		ver := readN(t, conn, 1)
		ulen := int(readN(t, conn, 1)[0])
		user := readN(t, conn, ulen)
		plenByte := readN(t, conn, 1)
		pass := readN(t, conn, int(plenByte[0]))
		authMsg = append(ver, byte(ulen))
		authMsg = append(authMsg, user...)
		authMsg = append(authMsg, plenByte[0])
		authMsg = append(authMsg, pass...)
		close(done)

		conn.Write([]byte{0x05, 0x00}) // auth OK
		reqHead := readN(t, conn, 5)   // VER CMD RSV ATYP LEN — parse the CONNECT request exactly, no fixed-size swallow
		readN(t, conn, int(reqHead[4])+2)
		conn.Write([]byte{0x05, 0x00, 0x00, 0x01, 0, 0, 0, 0, 0, 0})
		io.Copy(conn, conn)
	})

	dial := socks5Dialer(config.Proxy{Scheme: "socks5", Host: host, Port: port, User: sref("user"), Pass: sref("secret")})
	conn, err := dial(context.Background(), "tcp", "example.org:443")
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	<-done

	want := append([]byte{0x01, byte(len("user"))}, []byte("user")...)
	want = append(want, byte(len("secret")))
	want = append(want, []byte("secret")...)
	if string(authMsg) != string(want) {
		t.Errorf("auth subnegotiation = %v, want %v", authMsg, want)
	}
	if _, err := conn.Write([]byte("ok")); err != nil {
		t.Fatalf("tunnel write: %v", err)
	}
	if buf := readN(t, conn, 2); string(buf) != "ok" {
		t.Errorf("tunnel echo = %q", buf)
	}
}

func TestSocks5AuthFailureAndRefusal(t *testing.T) {
	// Server rejects the credentials.
	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		head := readN(t, conn, 2)
		readN(t, conn, int(head[1]))
		conn.Write([]byte{0x05, 0x02})
		readN(t, conn, 1) // RFC 1929 VER
		ul := int(readN(t, conn, 1)[0])
		readN(t, conn, ul)              // username
		pl := int(readN(t, conn, 1)[0]) // PLEN byte comes after the username
		readN(t, conn, pl)              // password
		conn.Write([]byte{0x01, 0x01})  // auth failed, wrong user/pass code
	})
	dial := socks5Dialer(config.Proxy{Scheme: "socks5", Host: host, Port: port, User: sref("u"), Pass: sref("p")})
	if _, err := dial(context.Background(), "tcp", "example.org:443"); err == nil || !strings.Contains(err.Error(), "authentication failed") {
		t.Errorf("auth failure err = %v", err)
	}

	// Auth OK but CONNECT refused (REP=5).
	host2, port2 := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		head := readN(t, conn, 2)
		readN(t, conn, int(head[1]))
		conn.Write([]byte{0x05, 0x00})
		reqHead := readN(t, conn, 5)
		readN(t, conn, int(reqHead[4])+2)
		conn.Write([]byte{0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0}) // connection refused
	})
	dial2 := socks5Dialer(config.Proxy{Scheme: "socks5", Host: host2, Port: port2})
	_, err := dial2(context.Background(), "tcp", "example.org:443")
	if err == nil || !strings.Contains(err.Error(), "connection refused") {
		t.Errorf("refusal err = %v", err)
	}
}

// ---------------------------------------------------------------------------
// SOCKS4 / 4a
// ---------------------------------------------------------------------------

func TestSocks4WireContract(t *testing.T) {
	var req []byte
	done := make(chan struct{}, 1)

	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		head := readN(t, conn, 8)          // VER CD PORT(2) IP(4) — canonical SOCKS4 order
		userField := readFieldNUL(t, conn) // USERID up to NUL (always present)
		hostField := readFieldNUL(t, conn) // hostname up to NUL (SOCKS4a rdns form)
		req = append(append(head, userField...), hostField...)
		close(done)
		conn.Write([]byte{0x00, 0x5A, 0, 0, 0, 0, 0, 0}) // granted
		io.Copy(conn, conn)
	})

	dial := socks4Dialer(config.Proxy{Scheme: "socks4", Host: host, Port: port, User: sref("bob")})
	conn, err := dial(context.Background(), "tcp", "example.org:443")
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	<-done

	// Canonical layout (python-socks parity): VER CD DSTPORT(2, BE) DSTIP(4),
	// then NUL-terminated USERID, then the NUL-terminated hostname. The dstip is
	// the SOCKS4a placeholder 0.0.0.x — proxy-side DNS keeps rdns semantics.
	want := []byte{0x04, 0x01, 0x01, 0xbb} // VER=4 CD=CONNECT port 443 BE
	want = append(want, 0x00, 0x00, 0x00, 0x01)
	want = append(want, []byte("bob")...)
	want = append(want, 0x00)
	want = append(want, []byte("example.org")...)
	want = append(want, 0x00)
	if string(req) != string(want) {
		t.Errorf("socks4 request = %v, want %v", req, want)
	}
	if _, err := conn.Write([]byte("x")); err != nil {
		t.Fatalf("tunnel write: %v", err)
	}
	if buf := readN(t, conn, 1); string(buf) != "x" {
		t.Errorf("tunnel echo = %q", buf)
	}
}

func TestSocks4Rejection(t *testing.T) {
	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		readN(t, conn, 8)
		conn.Write([]byte{0x00, 0x5B, 0, 0, 0, 0, 0, 0}) // rejected
	})
	dial := socks4Dialer(config.Proxy{Scheme: "socks4", Host: host, Port: port})
	_, err := dial(context.Background(), "tcp", "example.org:443")
	if err == nil || !strings.Contains(err.Error(), "connection refused") {
		t.Errorf("err = %v, want refusal surfaced", err)
	}
}

func TestSocks4RejectsIPv6Target(t *testing.T) {
	host, port := listenProxy(t, func(conn net.Conn) { conn.Close() }) // accepts, then gets out of the way
	dial := socks4Dialer(config.Proxy{Scheme: "socks4", Host: host, Port: port})
	if _, err := dial(context.Background(), "tcp", "[fe80::1]:443"); err == nil || !strings.Contains(err.Error(), "IPv6") {
		t.Errorf("err = %v, want a clean IPv6 refusal", err)
	}
}

// ---------------------------------------------------------------------------
// HTTP CONNECT
// ---------------------------------------------------------------------------

func TestHTTPConnectTunnel(t *testing.T) {
	var reqText string
	done := make(chan struct{}, 1)

	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		buf := make([]byte, 2048)
		total := 0
		for total < len(buf) {
			n, err := conn.Read(buf[total:])
			total += n
			if err != nil || strings.Contains(string(buf[:total]), "\r\n\r\n") {
				break
			}
		}
		reqText = string(buf[:total])
		close(done)
		conn.Write([]byte("HTTP/1.1 200 Connection established\r\nProxy-Agent: test\r\nX-Extra: 1\r\n\r\n"))
		io.Copy(conn, conn) // echo tunnel (header drain must not eat it)
	})

	dial := httpConnectDialer(config.Proxy{Scheme: "http", Host: host, Port: port, User: sref("u"), Pass: sref("p")})
	conn, err := dial(context.Background(), "tcp", "example.org:443")
	if err != nil {
		t.Fatalf("dial: %v", err)
	}
	defer conn.Close()
	<-done

	if !strings.HasPrefix(reqText, "CONNECT example.org:443 HTTP/1.1\r\n") {
		t.Errorf("request line wrong: %q", firstLine(reqText))
	}
	wantAuth := "Proxy-Authorization: Basic " + base64.StdEncoding.EncodeToString([]byte("u:p")) + "\r\n"
	if !strings.Contains(reqText, wantAuth) {
		t.Errorf("missing/incorrect basic auth in %q", reqText)
	}
	if _, err := conn.Write([]byte("tunnel-ok")); err != nil {
		t.Fatalf("tunnel write: %v", err)
	}
	if buf := readN(t, conn, 9); string(buf) != "tunnel-ok" {
		t.Errorf("tunnel echo = %q (header drain ate stream?)", buf)
	}
}

func TestHTTPConnectRefused(t *testing.T) {
	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		buf := make([]byte, 2048)
		for {
			n, err := conn.Read(buf)
			if err != nil || strings.Contains(string(buf[:n]), "\r\n\r\n") {
				break
			}
		}
		conn.Write([]byte("HTTP/1.1 407 Proxy Authentication Required\r\n\r\n"))
	})
	dial := httpConnectDialer(config.Proxy{Scheme: "http", Host: host, Port: port})
	_, err := dial(context.Background(), "tcp", "example.org:443")
	if err == nil || !strings.Contains(err.Error(), "HTTP 407") {
		t.Errorf("err = %v, want HTTP 407 surfaced", err)
	}
}

func TestProxyDialerTimesOutViaContext(t *testing.T) {
	// Listener accepts but never replies: the handshake must die with the ctx.
	host, port := listenProxy(t, func(conn net.Conn) {
		defer conn.Close()
		time.Sleep(5 * time.Second) // outlive the test; cleanup kills it anyway
	})
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()

	dial := socks5Dialer(config.Proxy{Scheme: "socks5", Host: host, Port: port})
	start := time.Now()
	if _, err := dial(ctx, "tcp", "example.org:443"); err == nil {
		t.Fatal("expected timeout error")
	}
	if elapsed := time.Since(start); elapsed > 2*time.Second {
		t.Errorf("handshake took %v — deadline not honored", elapsed)
	}
}

func firstLine(s string) string {
	if i := strings.IndexByte(s, '\n'); i >= 0 {
		return s[:i]
	}
	return s
}
