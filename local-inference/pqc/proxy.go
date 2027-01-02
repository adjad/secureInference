package main

import (
	"crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"encoding/base64"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strconv"
	"strings"
	"time"
)

func parseUpstream(raw string) (*url.URL, error) {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Scheme != "http" || parsed.Host == "" || parsed.User != nil ||
		(parsed.Path != "" && parsed.Path != "/") || parsed.RawQuery != "" || parsed.Fragment != "" ||
		!validURLPort(parsed) {
		return nil, errors.New("upstream must be a loopback HTTP URL")
	}
	ip := net.ParseIP(parsed.Hostname())
	if ip == nil || !ip.IsLoopback() {
		return nil, errors.New("upstream must use a loopback IP address")
	}
	return parsed, nil
}

func parseRemote(raw string) (*url.URL, error) {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Scheme != "https" || parsed.Host == "" || parsed.User != nil ||
		(parsed.Path != "" && parsed.Path != "/") || parsed.RawQuery != "" || parsed.Fragment != "" ||
		!validURLPort(parsed) || !validServerName(normalizeServerName(parsed.Hostname())) {
		return nil, errors.New("remote must be an HTTPS URL without credentials or a path")
	}
	return parsed, nil
}

func validURLPort(parsed *url.URL) bool {
	port := parsed.Port()
	if port == "" {
		return true
	}
	value, err := strconv.Atoi(port)
	return err == nil && value >= 1 && value <= 65535
}

const (
	localTokenHeader   = "X-Local-Inference-Token"
	maxHeaderBytes     = 64 << 10
	requestBodyTimeout = 30 * time.Second
	maxProxyRequests   = 16
)

// routedTransport sends model downloads through a transport without a
// response-header deadline; the Python server only responds after the
// download completes, which can legitimately take far longer than 30s.
type routedTransport struct {
	defaultTransport  http.RoundTripper
	downloadTransport http.RoundTripper
}

func (t routedTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	if request.URL.Path == "/api/admin/downloads" {
		return t.downloadTransport.RoundTrip(request)
	}
	return t.defaultTransport.RoundTrip(request)
}

func withDownloadTransport(transport http.RoundTripper) http.RoundTripper {
	if concrete, ok := transport.(*http.Transport); ok {
		download := concrete.Clone()
		download.ResponseHeaderTimeout = 0
		return routedTransport{defaultTransport: transport, downloadTransport: download}
	}
	return transport
}

func newLocalToken() (string, error) {
	value := make([]byte, 32)
	if _, err := rand.Read(value); err != nil {
		return "", errors.New("could not create local readiness token")
	}
	return base64.RawURLEncoding.EncodeToString(value), nil
}

func newProxyHandler(target *url.URL, transport http.RoundTripper) http.Handler {
	return newProxyHandlerWithToken(target, transport, "")
}

func newProxyHandlerWithToken(target *url.URL, transport http.RoundTripper, token string) http.Handler {
	proxy := &httputil.ReverseProxy{
		Rewrite: func(request *httputil.ProxyRequest) {
			request.SetURL(target)
			request.Out.Host = target.Host
			request.Out.URL.RawQuery = ""
			request.Out.Header.Del(localTokenHeader)
		},
		Transport:     withDownloadTransport(transport),
		FlushInterval: -1,
		ErrorLog:      log.New(io.Discard, "", 0),
		ErrorHandler: func(writer http.ResponseWriter, _ *http.Request, _ error) {
			http.Error(writer, "upstream unavailable", http.StatusBadGateway)
		},
		ModifyResponse: func(response *http.Response) error {
			response.Header.Del("Alt-Svc")
			response.Header.Set("Cache-Control", "no-store")
			return nil
		},
	}
	slots := make(chan struct{}, maxProxyRequests)
	return http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		if token != "" && subtle.ConstantTimeCompare([]byte(request.Header.Get(localTokenHeader)), []byte(token)) != 1 {
			http.Error(writer, "local helper authentication failed", http.StatusForbidden)
			return
		}
		if request.URL.RawPath != "" {
			http.NotFound(writer, request)
			return
		}
		sites := request.Header.Values("Sec-Fetch-Site")
		if len(sites) > 1 || (len(sites) == 1 &&
			(strings.EqualFold(sites[0], "cross-site") || strings.EqualFold(sites[0], "same-site"))) {
			http.Error(writer, "cross-site requests are not allowed", http.StatusForbidden)
			return
		}
		if request.URL.RawQuery != "" {
			http.Error(writer, "query parameters are not accepted", http.StatusBadRequest)
			return
		}
		switch request.URL.Path {
		case "/api/health", "/api/models", "/api/metrics":
			if request.Method != http.MethodGet {
				writer.Header().Set("Allow", http.MethodGet)
				http.Error(writer, "method not allowed", http.StatusMethodNotAllowed)
				return
			}
		case "/api/chat", "/api/admin/downloads", "/api/admin/register":
			if request.Method != http.MethodPost {
				writer.Header().Set("Allow", http.MethodPost)
				http.Error(writer, "method not allowed", http.StatusMethodNotAllowed)
				return
			}
		default:
			http.NotFound(writer, request)
			return
		}
		select {
		case slots <- struct{}{}:
			defer func() { <-slots }()
		default:
			http.Error(writer, "too many proxy requests", http.StatusServiceUnavailable)
			return
		}
		if request.ContentLength < -1 || request.ContentLength > maxBodyBytes {
			http.Error(writer, "request body is too large", http.StatusRequestEntityTooLarge)
			return
		}
		if request.Body != nil {
			request.Body = http.MaxBytesReader(writer, request.Body, maxBodyBytes)
			controller := http.NewResponseController(writer)
			if err := controller.SetReadDeadline(time.Now().Add(requestBodyTimeout)); err == nil {
				defer controller.SetReadDeadline(time.Time{})
			}
		}
		proxy.ServeHTTP(writer, request)
	})
}

func newHTTPServer(handler http.Handler) *http.Server {
	return &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 10 * time.Second,
		IdleTimeout:       120 * time.Second,
		MaxHeaderBytes:    maxHeaderBytes,
		ErrorLog:          log.New(io.Discard, "", 0),
	}
}

func listenLoopback(address string) (net.Listener, error) {
	host, _, err := net.SplitHostPort(address)
	if err != nil || (host != "127.0.0.1" && host != "::1") {
		return nil, errors.New("PQC listeners must use a loopback IP address")
	}
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return nil, errors.New("could not bind PQC loopback listener")
	}
	return listener, nil
}

var tailscaleCGNAT *net.IPNet

func init() {
	var err error
	_, tailscaleCGNAT, err = net.ParseCIDR("100.64.0.0/10")
	if err != nil {
		panic(err)
	}
}

func validServerListenIP(ip net.IP) bool {
	return ip != nil && (ip.IsLoopback() || tailscaleCGNAT.Contains(ip))
}

func listenServer(address string) (net.Listener, error) {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return nil, errors.New("invalid PQC server listen address")
	}
	ip := net.ParseIP(host)
	if ip == nil || ip.IsUnspecified() || ip.IsMulticast() || ip.IsLinkLocalUnicast() ||
		!validServerListenIP(ip) {
		return nil, errors.New("PQC server requires a loopback or Tailscale CGNAT address")
	}
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return nil, errors.New("could not bind PQC server listener")
	}
	return listener, nil
}

func upstreamTransport() *http.Transport {
	return &http.Transport{
		Proxy:                 nil,
		DialContext:           (&net.Dialer{Timeout: 10 * time.Second}).DialContext,
		ForceAttemptHTTP2:     false,
		DisableCompression:    true,
		ResponseHeaderTimeout: 30 * time.Second,
		TLSHandshakeTimeout:   15 * time.Second,
		ExpectContinueTimeout: time.Second,
		MaxIdleConns:          8,
		MaxIdleConnsPerHost:   2,
		MaxConnsPerHost:       8,
		IdleConnTimeout:       90 * time.Second,
	}
}

func clientTransport(config *tls.Config) *http.Transport {
	transport := upstreamTransport()
	transport.TLSClientConfig = config
	return transport
}
