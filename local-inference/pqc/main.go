package main

import (
	"context"
	"crypto/tls"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

// requirePQDebug refuses to run without the PQC-only Go debug settings, so
// a manual invocation cannot silently fall back to classical algorithms.
func requirePQDebug() error {
	seen := make(map[string]bool)
	for _, part := range strings.Split(os.Getenv("GODEBUG"), ",") {
		seen[strings.TrimSpace(part)] = true
	}
	if !seen["tlsauth=pq"] || !seen["tlskex=pq"] {
		return errors.New("GODEBUG must include tlsauth=pq and tlskex=pq")
	}
	return nil
}

func main() {
	if len(os.Args) < 2 {
		usage()
		os.Exit(2)
	}
	if err := requirePQDebug(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	var err error
	switch os.Args[1] {
	case "generate":
		err = runGenerate(os.Args[2:])
	case "server":
		err = runServer(os.Args[2:])
	case "client":
		err = runClient(os.Args[2:])
	case "verify":
		err = runVerify(os.Args[2:])
	default:
		usage()
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: pqc-tunnel generate|server|client|verify [options]")
}

func newFlagSet(name string) *flag.FlagSet {
	flags := flag.NewFlagSet(name, flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	return flags
}

func runGenerate(args []string) error {
	flags := newFlagSet("generate")
	out := flags.String("out", "", "empty provisioning output directory")
	serverName := flags.String("server-name", "", "server DNS name or IP address")
	days := flags.Int("days", 365, "leaf certificate validity in days")
	if err := flags.Parse(args); err != nil || flags.NArg() != 0 {
		return errors.New("invalid generate arguments")
	}
	if err := generatePKI(*out, *serverName, *days); err != nil {
		return err
	}
	fmt.Println("PQC provisioning created successfully")
	return nil
}

func runServer(args []string) error {
	flags := newFlagSet("server")
	listen := flags.String("listen", "127.0.0.1:8766", "loopback TLS listen address")
	upstream := flags.String("upstream", "http://127.0.0.1:8765", "loopback inference upstream")
	identity := flags.String("identity", "", "server identity directory")
	if err := flags.Parse(args); err != nil || flags.NArg() != 0 || *identity == "" {
		return errors.New("invalid server arguments")
	}
	return serveServer(*listen, *upstream, *identity)
}

func serveServer(listenAddress, upstreamAddress, identityDir string) error {
	target, err := parseUpstream(upstreamAddress)
	if err != nil {
		return err
	}
	id, err := loadIdentity(identityDir, "server")
	if err != nil {
		return err
	}
	config := baseTLSConfig()
	config.Certificates = []tls.Certificate{id.certificate}
	config.ClientAuth = tls.RequireAndVerifyClientCert
	config.ClientCAs = id.roots
	config.VerifyConnection = func(state tls.ConnectionState) error {
		return verifyConnection(state, id.pin)
	}
	listener, err := listenServer(listenAddress)
	if err != nil {
		return err
	}
	defer listener.Close()
	transport := upstreamTransport()
	defer transport.CloseIdleConnections()
	server := newHTTPServer(newProxyHandler(target, transport))
	tlsListener := tls.NewListener(listener, config)
	fmt.Printf("PQC server listening on %s\n", listener.Addr().String())
	return serveWithSignals(server, tlsListener)
}

func runClient(args []string) error {
	flags := newFlagSet("client")
	listen := flags.String("listen", "127.0.0.1:18766", "loopback HTTP proxy listen address")
	remote := flags.String("remote", "", "remote PQC TLS URL")
	identity := flags.String("identity", "", "client identity directory")
	serverName := flags.String("server-name", "", "optional certificate server name override")
	if err := flags.Parse(args); err != nil || flags.NArg() != 0 || *remote == "" || *identity == "" {
		return errors.New("invalid client arguments")
	}
	return serveClient(*listen, *remote, *identity, *serverName)
}

func serveClient(listenAddress, remoteAddress, identityDir, serverNameOverride string) error {
	remote, err := parseRemote(remoteAddress)
	if err != nil {
		return err
	}
	id, err := loadIdentity(identityDir, "client")
	if err != nil {
		return err
	}
	serverName := clientServerName(remote, id.serverName, serverNameOverride)
	if !validServerName(serverName) {
		return errors.New("invalid PQC server name")
	}
	config := baseTLSConfig()
	config.Certificates = []tls.Certificate{id.certificate}
	config.RootCAs = id.roots
	config.ServerName = serverName
	config.VerifyConnection = func(state tls.ConnectionState) error {
		return verifyConnection(state, id.pin)
	}
	transport := clientTransport(config)
	defer transport.CloseIdleConnections()
	listener, err := listenLoopback(listenAddress)
	if err != nil {
		return err
	}
	defer listener.Close()
	token, err := newLocalToken()
	if err != nil {
		return err
	}
	server := newHTTPServer(newProxyHandlerWithToken(remote, transport, token))
	fmt.Printf("PQC client proxy listening on %s\n", listener.Addr().String())
	if os.Getenv("PQC_READY_PIPE") == "1" {
		fmt.Printf("LOCAL_READY %s\n", token)
	}
	return serveWithSignals(server, listener)
}

func runVerify(args []string) error {
	flags := newFlagSet("verify")
	remote := flags.String("remote", "", "remote PQC TLS URL")
	identity := flags.String("identity", "", "client identity directory")
	serverName := flags.String("server-name", "", "optional certificate server name override")
	if err := flags.Parse(args); err != nil || flags.NArg() != 0 || *remote == "" || *identity == "" {
		return errors.New("invalid verify arguments")
	}
	return verifyRemote(*remote, *identity, *serverName)
}

func verifyRemote(remoteAddress, identityDir, serverNameOverride string) error {
	remote, err := parseRemote(remoteAddress)
	if err != nil {
		return err
	}
	id, err := loadIdentity(identityDir, "client")
	if err != nil {
		return err
	}
	serverName := clientServerName(remote, id.serverName, serverNameOverride)
	if !validServerName(serverName) {
		return errors.New("invalid PQC server name")
	}
	config := baseTLSConfig()
	config.Certificates = []tls.Certificate{id.certificate}
	config.RootCAs = id.roots
	config.ServerName = serverName
	config.VerifyConnection = func(state tls.ConnectionState) error {
		return verifyConnection(state, id.pin)
	}
	dialer := &net.Dialer{Timeout: 10 * time.Second}
	connection, err := tls.DialWithDialer(dialer, "tcp", remoteAddressWithPort(remote), config)
	if err != nil {
		return errors.New("PQC handshake failed")
	}
	defer connection.Close()
	state := connection.ConnectionState()
	if err := verifyConnection(state, id.pin); err != nil {
		return err
	}
	if len(state.PeerCertificates) == 0 {
		return errors.New("PQC peer identity missing")
	}
	fmt.Printf("negotiated_curve=%s\n", state.CurveID)
	fmt.Printf("negotiated_cipher=%s\n", tls.CipherSuiteName(state.CipherSuite))
	fmt.Printf("peer_identity=%s\n", state.PeerCertificates[0].SignatureAlgorithm)
	return nil
}

func clientServerName(remote *url.URL, provisionedName, override string) string {
	if override != "" {
		return normalizeServerName(override)
	}
	if provisionedName != "" {
		return provisionedName
	}
	return normalizeServerName(remote.Hostname())
}

func remoteAddressWithPort(remote *url.URL) string {
	port := remote.Port()
	if port == "" {
		port = "443"
	}
	return net.JoinHostPort(remote.Hostname(), port)
}

func serveWithSignals(server *http.Server, listener net.Listener) error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	errorChannel := make(chan error, 1)
	go func() {
		errorChannel <- server.Serve(listener)
	}()
	select {
	case err := <-errorChannel:
		if errors.Is(err, http.ErrServerClosed) {
			return nil
		}
		return errors.New("PQC HTTP service stopped")
	case <-ctx.Done():
		shutdownContext, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = server.Shutdown(shutdownContext)
		_ = server.Close()
		return nil
	}
}
