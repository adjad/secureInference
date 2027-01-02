package main

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strings"
	"time"

	"crypto/mldsa"
)

const maxBodyBytes = 1 << 20

type pkiManifest struct {
	KeyExchange   string `json:"key_exchange"`
	Signature     string `json:"signature"`
	ServerName    string `json:"server_name"`
	ServerCertPin string `json:"server_cert_sha256"`
	ClientCertPin string `json:"client_cert_sha256"`
	LeafNotAfter  string `json:"leaf_not_after"`
}

type identity struct {
	certificate tls.Certificate
	roots       *x509.CertPool
	pin         []byte
	serverName  string
}

// generatePKI provisions into a sibling temporary directory and renames it
// into place only on success, so a failed run never leaves a half-provisioned
// identity directory behind.
func generatePKI(outDir, serverName string, days int) error {
	if outDir == "" || serverName == "" || days < 1 || days > 3650 {
		return errors.New("invalid provisioning settings")
	}
	cleanOut := filepath.Clean(outDir)
	parent := filepath.Dir(cleanOut)
	if err := os.MkdirAll(parent, 0o700); err != nil {
		return errors.New("could not create provisioning parent directory")
	}
	tempDir, err := os.MkdirTemp(parent, ".pqc-generate-*")
	if err != nil {
		return errors.New("could not create provisioning staging directory")
	}
	if err := generatePKIInto(tempDir, serverName, days); err != nil {
		_ = os.RemoveAll(tempDir)
		return err
	}
	if _, err := os.Stat(cleanOut); err == nil {
		entries, readErr := os.ReadDir(cleanOut)
		if readErr != nil || len(entries) != 0 {
			_ = os.RemoveAll(tempDir)
			return errors.New("provisioning directory must be empty")
		}
		if err := os.Remove(cleanOut); err != nil {
			_ = os.RemoveAll(tempDir)
			return errors.New("could not replace empty provisioning directory")
		}
	}
	if err := os.Rename(tempDir, cleanOut); err != nil {
		_ = os.RemoveAll(tempDir)
		return errors.New("could not install provisioning directory")
	}
	return nil
}

func generatePKIInto(outDir, serverName string, days int) error {
	if outDir == "" || serverName == "" || days < 1 || days > 3650 {
		return errors.New("invalid provisioning settings")
	}
	serverName = normalizeServerName(serverName)
	if !validServerName(serverName) {
		return errors.New("invalid server name")
	}
	if err := os.MkdirAll(outDir, 0o700); err != nil {
		return errors.New("could not create provisioning directory")
	}
	entries, err := os.ReadDir(outDir)
	if err != nil || len(entries) != 0 {
		return errors.New("provisioning directory must be empty")
	}
	for _, dir := range []string{"ca", "server", "client"} {
		if err := os.Mkdir(filepath.Join(outDir, dir), 0o700); err != nil {
			return errors.New("could not create provisioning subdirectory")
		}
	}

	now := time.Now()
	serverCAKey, err := mldsa.GenerateKey(mldsa.MLDSA87())
	if err != nil {
		return errors.New("could not generate server CA key")
	}
	clientCAKey, err := mldsa.GenerateKey(mldsa.MLDSA87())
	if err != nil {
		return errors.New("could not generate client CA key")
	}
	serverKey, err := mldsa.GenerateKey(mldsa.MLDSA87())
	if err != nil {
		return errors.New("could not generate server key")
	}
	clientKey, err := mldsa.GenerateKey(mldsa.MLDSA87())
	if err != nil {
		return errors.New("could not generate client key")
	}

	serverCACert, serverCADER, err := createCA("Local Inference Server CA", serverCAKey, now)
	if err != nil {
		return err
	}
	clientCACert, clientCADER, err := createCA("Local Inference Client CA", clientCAKey, now)
	if err != nil {
		return err
	}
	leafNotBefore := now.Add(-5 * time.Minute)
	leafNotAfter := now.AddDate(0, 0, days)
	serverLeafDER, serverLeaf, err := createLeaf("Local Inference Server", serverName, true, serverKey, serverCAKey, serverCACert, leafNotBefore, leafNotAfter)
	if err != nil {
		return err
	}
	clientLeafDER, clientLeaf, err := createLeaf("Local Inference Mac Client", "", false, clientKey, clientCAKey, clientCACert, leafNotBefore, leafNotAfter)
	if err != nil {
		return err
	}

	serverPin := certificatePin(serverLeaf)
	clientPin := certificatePin(clientLeaf)
	if err := writePrivateKey(filepath.Join(outDir, "ca", "server-ca.key"), serverCAKey); err != nil {
		return err
	}
	if err := writePrivateKey(filepath.Join(outDir, "ca", "client-ca.key"), clientCAKey); err != nil {
		return err
	}
	if err := writeCertificate(filepath.Join(outDir, "ca", "server-ca.crt"), serverCADER); err != nil {
		return err
	}
	if err := writeCertificate(filepath.Join(outDir, "ca", "client-ca.crt"), clientCADER); err != nil {
		return err
	}
	if err := writePrivateKey(filepath.Join(outDir, "server", "server.key"), serverKey); err != nil {
		return err
	}
	if err := writePrivateKey(filepath.Join(outDir, "client", "client.key"), clientKey); err != nil {
		return err
	}
	if err := writeCertificateChain(filepath.Join(outDir, "server", "server.crt"), serverLeafDER, serverCADER); err != nil {
		return err
	}
	if err := writeCertificateChain(filepath.Join(outDir, "client", "client.crt"), clientLeafDER, clientCADER); err != nil {
		return err
	}
	if err := writeCertificate(filepath.Join(outDir, "server", "client-ca.crt"), clientCADER); err != nil {
		return err
	}
	if err := writeCertificate(filepath.Join(outDir, "client", "server-ca.crt"), serverCADER); err != nil {
		return err
	}
	if err := writePublicFile(filepath.Join(outDir, "server", "client.pin"), []byte(clientPin+"\n")); err != nil {
		return err
	}
	if err := writePublicFile(filepath.Join(outDir, "client", "server.pin"), []byte(serverPin+"\n")); err != nil {
		return err
	}
	if err := writePublicFile(filepath.Join(outDir, "client", "server-name"), []byte(serverName+"\n")); err != nil {
		return err
	}
	manifest := pkiManifest{
		KeyExchange:   "ML-KEM-1024",
		Signature:     "ML-DSA-87",
		ServerName:    serverName,
		ServerCertPin: serverPin,
		ClientCertPin: clientPin,
		LeafNotAfter:  leafNotAfter.UTC().Format(time.RFC3339),
	}
	manifestJSON, err := json.MarshalIndent(manifest, "", "  ")
	if err != nil {
		return errors.New("could not encode provisioning manifest")
	}
	if err := writePublicFile(filepath.Join(outDir, "manifest.json"), append(manifestJSON, '\n')); err != nil {
		return err
	}
	return nil
}

func createCA(commonName string, key *mldsa.PrivateKey, now time.Time) (*x509.Certificate, []byte, error) {
	serial, err := randomSerial()
	if err != nil {
		return nil, nil, errors.New("could not create certificate serial")
	}
	template := &x509.Certificate{
		SerialNumber:          serial,
		Subject:               pkix.Name{CommonName: commonName},
		NotBefore:             now.Add(-time.Hour),
		NotAfter:              now.AddDate(10, 0, 0),
		KeyUsage:              x509.KeyUsageCertSign | x509.KeyUsageCRLSign,
		BasicConstraintsValid: true,
		IsCA:                  true,
		MaxPathLen:            0,
		MaxPathLenZero:        true,
		SignatureAlgorithm:    x509.MLDSA87,
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, key.PublicKey(), key)
	if err != nil {
		return nil, nil, errors.New("could not create PQC CA certificate")
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		return nil, nil, errors.New("could not parse PQC CA certificate")
	}
	return cert, der, nil
}

func createLeaf(commonName, serverName string, server bool, key, caKey *mldsa.PrivateKey, caCert *x509.Certificate, notBefore, notAfter time.Time) ([]byte, *x509.Certificate, error) {
	serial, err := randomSerial()
	if err != nil {
		return nil, nil, errors.New("could not create certificate serial")
	}
	extUsage := x509.ExtKeyUsageClientAuth
	if server {
		extUsage = x509.ExtKeyUsageServerAuth
	}
	template := &x509.Certificate{
		SerialNumber:          serial,
		Subject:               pkix.Name{CommonName: commonName},
		NotBefore:             notBefore,
		NotAfter:              notAfter,
		KeyUsage:              x509.KeyUsageDigitalSignature,
		ExtKeyUsage:           []x509.ExtKeyUsage{extUsage},
		BasicConstraintsValid: true,
		SignatureAlgorithm:    x509.MLDSA87,
	}
	if server {
		if ip := net.ParseIP(serverName); ip != nil {
			template.IPAddresses = []net.IP{ip}
		} else {
			template.DNSNames = []string{serverName}
		}
	}
	der, err := x509.CreateCertificate(rand.Reader, template, caCert, key.PublicKey(), caKey)
	if err != nil {
		return nil, nil, errors.New("could not create PQC leaf certificate")
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		return nil, nil, errors.New("could not parse PQC leaf certificate")
	}
	return der, cert, nil
}

func randomSerial() (*big.Int, error) {
	limit := new(big.Int).Lsh(big.NewInt(1), 128)
	serial, err := rand.Int(rand.Reader, limit)
	if err != nil {
		return nil, err
	}
	if serial.Sign() == 0 {
		serial.SetInt64(1)
	}
	return serial, nil
}

func certificatePin(cert *x509.Certificate) string {
	digest := sha256.Sum256(cert.Raw)
	return hex.EncodeToString(digest[:])
}

func writePrivateKey(path string, key *mldsa.PrivateKey) error {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return errors.New("could not encode PQC private key")
	}
	return writeNewFile(path, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), 0o600)
}

func writeCertificate(path string, der []byte) error {
	return writePublicFile(path, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}))
}

func writeCertificateChain(path string, leafDER, caDER []byte) error {
	leafPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: leafDER})
	caPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: caDER})
	return writePublicFile(path, append(leafPEM, caPEM...))
}

func writePublicFile(path string, data []byte) error {
	return writeNewFile(path, data, 0o644)
}

func writeNewFile(path string, data []byte, mode os.FileMode) error {
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode)
	if err != nil {
		return errors.New("refusing to overwrite or create a provisioning file")
	}
	written := 0
	for written < len(data) {
		n, writeErr := file.Write(data[written:])
		if writeErr != nil {
			_ = file.Close()
			return errors.New("could not write provisioning file")
		}
		if n == 0 {
			_ = file.Close()
			return errors.New("could not write provisioning file")
		}
		written += n
	}
	if err := file.Sync(); err != nil {
		_ = file.Close()
		return errors.New("could not flush provisioning file")
	}
	if err := file.Close(); err != nil {
		return errors.New("could not close provisioning file")
	}
	return nil
}

func loadIdentity(dir, role string) (*identity, error) {
	if role != "server" && role != "client" {
		return nil, errors.New("invalid identity role")
	}
	certName, keyName, caName, pinName := "client.crt", "client.key", "server-ca.crt", "server.pin"
	if role == "server" {
		certName, keyName, caName, pinName = "server.crt", "server.key", "client-ca.crt", "client.pin"
	}
	keyInfo, err := os.Stat(filepath.Join(dir, keyName))
	if err != nil || keyInfo.Mode().Perm()&0o077 != 0 {
		return nil, fmt.Errorf("invalid %s PQC private key permissions", role)
	}
	certificate, err := tls.LoadX509KeyPair(filepath.Join(dir, certName), filepath.Join(dir, keyName))
	if err != nil || len(certificate.Certificate) == 0 {
		return nil, fmt.Errorf("could not load %s PQC identity", role)
	}
	for _, der := range certificate.Certificate {
		cert, err := x509.ParseCertificate(der)
		if err != nil || !validPQCertificate(cert) {
			return nil, fmt.Errorf("invalid %s PQC certificate chain", role)
		}
	}
	leaf, err := x509.ParseCertificate(certificate.Certificate[0])
	if err != nil {
		return nil, fmt.Errorf("could not parse %s PQC leaf", role)
	}
	if !leaf.NotAfter.After(time.Now()) || !leaf.NotBefore.Before(time.Now().Add(5*time.Minute)) {
		return nil, fmt.Errorf("expired %s PQC leaf certificate", role)
	}
	certificate.Leaf = leaf
	certificate.SupportedSignatureAlgorithms = []tls.SignatureScheme{tls.MLDSA87}
	caPEM, err := os.ReadFile(filepath.Join(dir, caName))
	if err != nil || validateCAPEM(caPEM) != nil {
		return nil, fmt.Errorf("invalid %s PQC trust anchor", role)
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(caPEM) {
		return nil, fmt.Errorf("could not load %s PQC trust anchor", role)
	}
	pinText, err := os.ReadFile(filepath.Join(dir, pinName))
	if err != nil {
		return nil, fmt.Errorf("missing %s PQC certificate pin", role)
	}
	pin, err := hex.DecodeString(strings.TrimSpace(string(pinText)))
	if err != nil || len(pin) != sha256.Size {
		return nil, fmt.Errorf("invalid %s PQC certificate pin", role)
	}
	result := &identity{certificate: certificate, roots: roots, pin: pin}
	if role == "client" {
		if name, err := os.ReadFile(filepath.Join(dir, "server-name")); err == nil {
			result.serverName = normalizeServerName(strings.TrimSpace(string(name)))
		}
	}
	return result, nil
}

func validPQCertificate(cert *x509.Certificate) bool {
	if cert == nil || cert.PublicKeyAlgorithm != x509.MLDSA || cert.SignatureAlgorithm != x509.MLDSA87 {
		return false
	}
	key, ok := cert.PublicKey.(*mldsa.PublicKey)
	return ok && key.Parameters() == mldsa.MLDSA87()
}

func validateCAPEM(data []byte) error {
	count := 0
	for len(data) > 0 {
		block, rest := pem.Decode(data)
		if block == nil {
			break
		}
		data = rest
		if block.Type != "CERTIFICATE" {
			continue
		}
		cert, err := x509.ParseCertificate(block.Bytes)
		if err != nil || !validPQCertificate(cert) || !cert.IsCA {
			return errors.New("invalid PQC CA certificate")
		}
		count++
	}
	if count == 0 {
		return errors.New("no PQC CA certificates")
	}
	return nil
}

func baseTLSConfig() *tls.Config {
	return &tls.Config{
		MinVersion:             tls.VersionTLS13,
		MaxVersion:             tls.VersionTLS13,
		CurvePreferences:       []tls.CurveID{tls.MLKEM1024},
		NextProtos:             []string{"http/1.1"},
		SessionTicketsDisabled: true,
	}
}

func verifyConnection(state tls.ConnectionState, pin []byte) error {
	if state.Version != tls.VersionTLS13 || state.CurveID != tls.MLKEM1024 {
		return errors.New("PQC key-exchange policy violation")
	}
	if state.DidResume || state.NegotiatedProtocol != "http/1.1" {
		return errors.New("PQC connection policy violation")
	}
	if len(state.PeerCertificates) == 0 || len(state.VerifiedChains) == 0 {
		return errors.New("PQC peer verification failed")
	}
	leaf := state.PeerCertificates[0]
	if !validPQCertificate(leaf) {
		return errors.New("PQC peer identity policy violation")
	}
	digest := sha256.Sum256(leaf.Raw)
	if subtle.ConstantTimeCompare(digest[:], pin) != 1 {
		return errors.New("PQC certificate pin mismatch")
	}
	return nil
}

func normalizeServerName(name string) string {
	name = strings.TrimSpace(name)
	if strings.HasPrefix(name, "[") && strings.HasSuffix(name, "]") {
		return strings.TrimSuffix(strings.TrimPrefix(name, "["), "]")
	}
	return name
}

func validServerName(name string) bool {
	if name == "" || len(name) > 255 || strings.ContainsAny(name, " \t\r\n/@") {
		return false
	}
	if net.ParseIP(name) != nil {
		return true
	}
	for _, char := range name {
		if (char >= 'a' && char <= 'z') || (char >= 'A' && char <= 'Z') ||
			(char >= '0' && char <= '9') || char == '-' || char == '.' || char == '_' {
			continue
		}
		return false
	}
	return true
}
