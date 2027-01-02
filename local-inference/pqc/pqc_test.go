package main

import (
	"bytes"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func generateTestPKI(t *testing.T) string {
	t.Helper()
	dir := filepath.Join(t.TempDir(), "provision")
	if err := generatePKI(dir, "localhost", 30); err != nil {
		t.Fatalf("generatePKI: %v", err)
	}
	return dir
}

func TestGeneratePKIAndLoadIdentities(t *testing.T) {
	dir := generateTestPKI(t)
	for _, path := range []string{
		filepath.Join(dir, "ca", "server-ca.key"),
		filepath.Join(dir, "ca", "client-ca.key"),
		filepath.Join(dir, "server", "server.key"),
		filepath.Join(dir, "client", "client.key"),
	} {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatal(err)
		}
		if info.Mode().Perm() != 0o600 {
			t.Fatalf("private key mode for %s is %o", path, info.Mode().Perm())
		}
	}
	manifestData, err := os.ReadFile(filepath.Join(dir, "manifest.json"))
	if err != nil {
		t.Fatal(err)
	}
	var manifest pkiManifest
	if err := json.Unmarshal(manifestData, &manifest); err != nil {
		t.Fatal(err)
	}
	if manifest.KeyExchange != "ML-KEM-1024" || manifest.Signature != "ML-DSA-87" {
		t.Fatalf("unexpected manifest algorithms: %+v", manifest)
	}
	serverIdentity, err := loadIdentity(filepath.Join(dir, "server"), "server")
	if err != nil {
		t.Fatal(err)
	}
	clientIdentity, err := loadIdentity(filepath.Join(dir, "client"), "client")
	if err != nil {
		t.Fatal(err)
	}
	if len(serverIdentity.certificate.SupportedSignatureAlgorithms) != 1 || serverIdentity.certificate.SupportedSignatureAlgorithms[0] != tls.MLDSA87 {
		t.Fatal("server certificate is not restricted to ML-DSA-87")
	}
	if len(clientIdentity.certificate.SupportedSignatureAlgorithms) != 1 || clientIdentity.certificate.SupportedSignatureAlgorithms[0] != tls.MLDSA87 {
		t.Fatal("client certificate is not restricted to ML-DSA-87")
	}
	privateKeyPath := filepath.Join(dir, "server", "server.key")
	before, err := os.ReadFile(privateKeyPath)
	if err != nil {
		t.Fatal(err)
	}
	if err := generatePKI(dir, "localhost", 30); err == nil {
		t.Fatal("generation unexpectedly overwrote an existing identity")
	}
	after, err := os.ReadFile(privateKeyPath)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, after) {
		t.Fatal("private key changed after refused regeneration")
	}
}

func TestMutualPQCHandshakeAndPolicy(t *testing.T) {
	dir := generateTestPKI(t)
	serverIdentity, err := loadIdentity(filepath.Join(dir, "server"), "server")
	if err != nil {
		t.Fatal(err)
	}
	clientIdentity, err := loadIdentity(filepath.Join(dir, "client"), "client")
	if err != nil {
		t.Fatal(err)
	}
	serverConfig := baseTLSConfig()
	serverConfig.Certificates = []tls.Certificate{serverIdentity.certificate}
	serverConfig.ClientAuth = tls.RequireAndVerifyClientCert
	serverConfig.ClientCAs = serverIdentity.roots
	serverConfig.VerifyConnection = func(state tls.ConnectionState) error {
		return verifyConnection(state, serverIdentity.pin)
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server := newHTTPServer(http.HandlerFunc(func(writer http.ResponseWriter, _ *http.Request) {
		_, _ = writer.Write([]byte("ok"))
	}))
	go func() { _ = server.Serve(tls.NewListener(listener, serverConfig)) }()
	defer server.Close()

	clientConfig := baseTLSConfig()
	clientConfig.Certificates = []tls.Certificate{clientIdentity.certificate}
	clientConfig.RootCAs = clientIdentity.roots
	clientConfig.ServerName = "localhost"
	clientConfig.VerifyConnection = func(state tls.ConnectionState) error {
		return verifyConnection(state, clientIdentity.pin)
	}
	connection, err := tls.Dial("tcp", listener.Addr().String(), clientConfig)
	if err != nil {
		t.Fatalf("mutual PQC handshake: %v", err)
	}
	state := connection.ConnectionState()
	connection.Close()
	if state.CurveID != tls.MLKEM1024 || state.Version != tls.VersionTLS13 {
		t.Fatalf("unexpected negotiated security state: %+v", state)
	}
	if state.DidResume {
		t.Fatal("session resumption was not disabled")
	}
	if err := verifyConnection(state, clientIdentity.pin); err != nil {
		t.Fatal(err)
	}
	classicalIdentityState := state
	classicalIdentityState.PeerCertificates = append([]*x509.Certificate(nil), state.PeerCertificates...)
	classicalCertificate := *classicalIdentityState.PeerCertificates[0]
	classicalCertificate.PublicKeyAlgorithm = x509.ECDSA
	classicalCertificate.SignatureAlgorithm = x509.ECDSAWithSHA256
	classicalIdentityState.PeerCertificates[0] = &classicalCertificate
	if err := verifyConnection(classicalIdentityState, clientIdentity.pin); err == nil {
		t.Fatal("classical certificate identity was accepted")
	}

	badPinConfig := clientConfig.Clone()
	badPinConfig.VerifyConnection = func(state tls.ConnectionState) error {
		return verifyConnection(state, make([]byte, 32))
	}
	badConnection, err := tls.Dial("tcp", listener.Addr().String(), badPinConfig)
	if err == nil {
		badConnection.Close()
		t.Fatal("certificate pin mismatch was accepted")
	}

	classicalConfig := clientConfig.Clone()
	classicalConfig.CurvePreferences = []tls.CurveID{tls.X25519}
	classicalConnection, err := tls.Dial("tcp", listener.Addr().String(), classicalConfig)
	if err == nil {
		classicalConnection.Close()
		t.Fatal("classical-only key exchange was accepted")
	}
}

func TestProxyRoutesAndStreaming(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		switch request.URL.Path {
		case "/api/health":
			writer.Header().Set("Content-Type", "application/json")
			_, _ = writer.Write([]byte(`{"ok":true,"service":"local-inference"}`))
		case "/api/models":
			writer.Header().Set("Content-Type", "application/json")
			_, _ = writer.Write([]byte(`{"data":[{"id":"model-a"}]}`))
		case "/api/chat":
			writer.Header().Set("Content-Type", "text/event-stream")
			_, _ = writer.Write([]byte("data: [DONE]\n\n"))
		default:
			http.NotFound(writer, request)
		}
	}))
	defer upstream.Close()
	target, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	proxy := httptest.NewServer(newProxyHandler(target, upstreamTransport()))
	defer proxy.Close()

	request := func(method, path string, headers map[string]string) (int, []byte) {
		req, err := http.NewRequest(method, proxy.URL+path, nil)
		if err != nil {
			t.Fatal(err)
		}
		for name, value := range headers {
			req.Header.Set(name, value)
		}
		response, err := proxy.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer response.Body.Close()
		body, err := io.ReadAll(response.Body)
		if err != nil {
			t.Fatal(err)
		}
		return response.StatusCode, body
	}
	if status, body := request(http.MethodGet, "/api/health", nil); status != 200 || !bytes.Contains(body, []byte("local-inference")) {
		t.Fatalf("health proxy failed: %d %s", status, body)
	}
	if status, body := request(http.MethodGet, "/api/models", nil); status != 200 || !bytes.Contains(body, []byte("model-a")) {
		t.Fatalf("models proxy failed: %d %s", status, body)
	}
	if status, body := request(http.MethodPost, "/api/chat", nil); status != 200 || !bytes.Contains(body, []byte("[DONE]")) {
		t.Fatalf("chat proxy failed: %d %s", status, body)
	}
	if status, _ := request(http.MethodGet, "/", nil); status != 404 {
		t.Fatalf("unknown route returned %d", status)
	}
	if status, _ := request(http.MethodGet, "/api/health?query=1", nil); status != 400 {
		t.Fatalf("query route returned %d", status)
	}
	if status, _ := request(http.MethodPost, "/api/health", nil); status != 405 {
		t.Fatalf("wrong method returned %d", status)
	}
	if status, _ := request(http.MethodGet, "/api/health", map[string]string{"Sec-Fetch-Site": "cross-site"}); status != 403 {
		t.Fatalf("cross-site request returned %d", status)
	}
	if status, _ := request(http.MethodGet, "/api/health", map[string]string{"Sec-Fetch-Site": "Cross-Site"}); status != 403 {
		t.Fatalf("mixed-case cross-site request returned %d", status)
	}
	if status, _ := request(http.MethodGet, "/api/%68ealth", nil); status != 404 {
		t.Fatalf("encoded path returned %d", status)
	}
}

func TestProxyMetricsAndAdminRoutes(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		if request.Header.Get(localTokenHeader) != "" {
			t.Error("local token was forwarded upstream")
		}
		switch request.URL.Path {
		case "/api/metrics":
			_, _ = writer.Write([]byte(`{"cpuPercent":1}`))
		case "/api/admin/downloads", "/api/admin/register":
			_, _ = writer.Write([]byte(`{"ok":true}`))
		default:
			http.NotFound(writer, request)
		}
	}))
	defer upstream.Close()
	target, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	proxy := httptest.NewServer(newProxyHandlerWithToken(target, upstreamTransport(), "test-token"))
	defer proxy.Close()

	do := func(method, path string) int {
		req, err := http.NewRequest(method, proxy.URL+path, nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set(localTokenHeader, "test-token")
		resp, err := proxy.Client().Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		_, _ = io.Copy(io.Discard, resp.Body)
		return resp.StatusCode
	}
	if status := do(http.MethodGet, "/api/metrics"); status != http.StatusOK {
		t.Fatalf("metrics proxy returned %d", status)
	}
	if status := do(http.MethodPost, "/api/admin/downloads"); status != http.StatusOK {
		t.Fatalf("downloads proxy returned %d", status)
	}
	if status := do(http.MethodPost, "/api/admin/register"); status != http.StatusOK {
		t.Fatalf("register proxy returned %d", status)
	}
	if status := do(http.MethodPost, "/api/metrics"); status != http.StatusMethodNotAllowed {
		t.Fatalf("wrong metrics method returned %d", status)
	}
	if status := do(http.MethodGet, "/api/admin/downloads"); status != http.StatusMethodNotAllowed {
		t.Fatalf("wrong downloads method returned %d", status)
	}
	if status := do(http.MethodGet, "/api/unknown"); status != http.StatusNotFound {
		t.Fatalf("unknown route returned %d", status)
	}
}

func TestRequirePQDebug(t *testing.T) {
	t.Setenv("GODEBUG", "tlsauth=pq,tlskex=pq")
	if err := requirePQDebug(); err != nil {
		t.Fatal(err)
	}
	t.Setenv("GODEBUG", "tlsauth=pq")
	if err := requirePQDebug(); err == nil {
		t.Fatal("missing tlskex=pq was accepted")
	}
	t.Setenv("GODEBUG", "")
	if err := requirePQDebug(); err == nil {
		t.Fatal("empty GODEBUG was accepted")
	}
}

func TestServerListenIPPolicy(t *testing.T) {
	for _, allowed := range []string{"127.0.0.1", "::1", "100.64.0.1", "100.127.255.254"} {
		if !validServerListenIP(net.ParseIP(allowed)) {
			t.Fatalf("server listen IP %s was rejected", allowed)
		}
	}
	for _, rejected := range []string{"192.168.1.1", "10.0.0.1", "8.8.8.8", "0.0.0.0", "100.128.0.1", "fe80::1"} {
		if validServerListenIP(net.ParseIP(rejected)) {
			t.Fatalf("server listen IP %s was accepted", rejected)
		}
	}
}

func TestListenerPolicies(t *testing.T) {
	if _, err := listenLoopback("0.0.0.0:0"); err == nil {
		t.Fatal("wildcard loopback listener was accepted")
	}
	if _, err := listenServer("0.0.0.0:0"); err == nil {
		t.Fatal("wildcard PQC server listener was accepted")
	}
	listener, err := listenServer("127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	_ = listener.Close()
}

func TestLocalTokenAndBodyLimits(t *testing.T) {
	tokenHeaders := make(chan string, 4)
	bodySizes := make(chan int, 4)
	upstream := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		tokenHeaders <- request.Header.Get(localTokenHeader)
		body, _ := io.ReadAll(request.Body)
		bodySizes <- len(body)
		writer.WriteHeader(http.StatusOK)
		_, _ = writer.Write([]byte("ok"))
	}))
	defer upstream.Close()
	target, err := url.Parse(upstream.URL)
	if err != nil {
		t.Fatal(err)
	}
	proxy := httptest.NewServer(newProxyHandlerWithToken(target, upstreamTransport(), "test-token"))
	defer proxy.Close()

	doRequest := func(method, path string, body io.Reader, contentLength int64, token string) *http.Response {
		request, err := http.NewRequest(method, proxy.URL+path, body)
		if err != nil {
			t.Fatal(err)
		}
		request.ContentLength = contentLength
		if token != "" {
			request.Header.Set(localTokenHeader, token)
		}
		response, err := proxy.Client().Do(request)
		if err != nil {
			t.Fatal(err)
		}
		return response
	}

	for _, token := range []string{"", "wrong"} {
		response := doRequest(http.MethodGet, "/api/health", nil, 0, token)
		if response.StatusCode != http.StatusForbidden {
			t.Fatalf("token %q returned %d", token, response.StatusCode)
		}
		response.Body.Close()
	}
	select {
	case <-tokenHeaders:
		t.Fatal("unauthenticated request reached upstream")
	default:
	}

	response := doRequest(http.MethodGet, "/api/health", nil, 0, "test-token")
	if response.StatusCode != http.StatusOK {
		t.Fatalf("valid token returned %d", response.StatusCode)
	}
	response.Body.Close()
	if got := <-tokenHeaders; got != "" {
		t.Fatal("local token was forwarded upstream")
	}
	if size := <-bodySizes; size != 0 {
		t.Fatalf("unexpected GET body size %d", size)
	}

	response = doRequest(
		http.MethodPost,
		"/api/chat",
		strings.NewReader(strings.Repeat("x", maxBodyBytes+1)),
		int64(maxBodyBytes+1),
		"test-token",
	)
	if response.StatusCode != http.StatusRequestEntityTooLarge {
		t.Fatalf("declared oversized body returned %d", response.StatusCode)
	}
	response.Body.Close()

	response = doRequest(
		http.MethodPost,
		"/api/chat",
		io.NopCloser(strings.NewReader(strings.Repeat("x", maxBodyBytes+1))),
		-1,
		"test-token",
	)
	if response.StatusCode == http.StatusOK {
		t.Fatal("chunked oversized body was accepted")
	}
	response.Body.Close()
	select {
	case size := <-bodySizes:
		if size > maxBodyBytes {
			t.Fatalf("upstream received %d body bytes", size)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("chunked request did not reach the bounded upstream path")
	}
}
