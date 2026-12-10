package ilink

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Exercise the HTTP client and redirect policy without opening a listener.
type fixtureTransport http.HandlerFunc

func (handle fixtureTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	recorder := httptest.NewRecorder()
	handle(recorder, r)
	return recorder.Result(), nil
}

func TestEncryptDecryptRoundTripAndParseAESKey(t *testing.T) {
	mk, err := GenerateMediaKey()
	if err != nil {
		t.Fatalf("GenerateMediaKey: %v", err)
	}

	// 1. 32-char hex string (image_item.aeskey)
	k1, err := ParseAESKey(mk.Hex)
	if err != nil || !bytes.Equal(k1, mk.Raw) {
		t.Fatalf("ParseAESKey(hex) failed: err=%v", err)
	}
	// 2. base64(16 raw bytes) (image_item.media.aes_key)
	k2, err := ParseAESKey(base64.StdEncoding.EncodeToString(mk.Raw))
	if err != nil || !bytes.Equal(k2, mk.Raw) {
		t.Fatalf("ParseAESKey(b64 raw) failed: err=%v", err)
	}
	// 3. base64(32 hex ascii) (file_item.media.aes_key)
	k3, err := ParseAESKey(mk.Base64)
	if err != nil || !bytes.Equal(k3, mk.Raw) {
		t.Fatalf("ParseAESKey(b64 hex) failed: err=%v", err)
	}
	// Priority fallback: empty first candidate falls back to second
	k4, err := ParseAESKey("", mk.Base64)
	if err != nil || !bytes.Equal(k4, mk.Raw) {
		t.Fatalf("ParseAESKey(fallback) failed: err=%v", err)
	}

	// Round-trip encrypt/decrypt across block-aligned and non-aligned lengths
	for _, size := range []int{1, 15, 16, 17, 31, 32, 4097} {
		plain := bytes.Repeat([]byte("A"), size)
		ct, err := EncryptForCDN(plain, mk.Raw)
		if err != nil {
			t.Fatalf("EncryptForCDN(%d): %v", size, err)
		}
		got, err := DecryptFromCDN(ct, mk.Raw)
		if err != nil {
			t.Fatalf("DecryptFromCDN(%d): %v", size, err)
		}
		if !bytes.Equal(got, plain) {
			t.Fatalf("round-trip mismatch for size %d", size)
		}
	}
}

func TestDownloadMediaAndSaveAttachment(t *testing.T) {
	mk, err := GenerateMediaKey()
	if err != nil {
		t.Fatal(err)
	}
	// Fake DOCX (ZIP magic header + content)
	plainDocx := append([]byte{'P', 'K', 0x03, 0x04}, []byte("mock-docx-content-莫淇茗论文")...)
	ctDocx, err := EncryptForCDN(plainDocx, mk.Raw)
	if err != nil {
		t.Fatal(err)
	}
	plainJpg := append([]byte{0xFF, 0xD8, 0xFF, 0xE0}, []byte("mock-jpg")...)
	ctJpg, err := EncryptForCDN(plainJpg, mk.Raw)
	if err != nil {
		t.Fatal(err)
	}

	wantParam := "abc+def/ghi=123"
	const fixtureURL = "https://media.test"
	transport := fixtureTransport(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/redirect":
			http.Redirect(w, r, "http://media.test/full", http.StatusFound)
		case "/download":
			if got := r.URL.Query().Get("encrypted_query_param"); got != wantParam {
				http.Error(w, "bad query param: "+got, http.StatusBadRequest)
				return
			}
			w.Write(ctDocx)
		case "/full":
			w.Write(ctJpg)
		default:
			http.NotFound(w, r)
		}
	})

	c := NewClient(&Credentials{BaseURL: fixtureURL})
	c.cdnBaseURL = fixtureURL
	c.mediaClient = &http.Client{Transport: transport}
	if _, err := c.CDNDownload(context.Background(), nil, "http://example.invalid/file"); err == nil || !strings.Contains(err.Error(), "HTTPS") {
		t.Fatalf("expected HTTPS validation, got %v", err)
	}

	if _, err := c.CDNDownload(context.Background(), nil, fixtureURL+"/redirect"); err == nil || !strings.Contains(err.Error(), "HTTPS") {
		t.Fatalf("expected downgrade rejection, got %v", err)
	}

	// 1. FileItem style: encrypt_query_param with special chars + base64(hex) key
	gotDocx, err := c.DownloadMedia(context.Background(), &MediaInfo{
		EncryptQueryParam: wantParam,
		AESKey:            mk.Base64,
		EncryptType:       1,
	}, "")
	if err != nil {
		t.Fatalf("DownloadMedia(docx): %v", err)
	}
	if !bytes.Equal(gotDocx, plainDocx) {
		t.Fatalf("docx content mismatch")
	}

	// 2. ImageItem style: full_url + item-level hex aeskey
	gotJpg, err := c.DownloadMedia(context.Background(), &MediaInfo{
		FullURL:     fixtureURL + "/full",
		EncryptType: 1,
	}, "", hex.EncodeToString(mk.Raw))
	if err != nil {
		t.Fatalf("DownloadMedia(jpg): %v", err)
	}
	if !bytes.Equal(gotJpg, plainJpg) {
		t.Fatalf("jpg content mismatch")
	}

	// 3. SaveAttachment: preserves Chinese name, blocks traversal, detects image ext, handles collisions
	tmpDir := t.TempDir()
	p1, err := SaveAttachment(tmpDir, "file", "../../莫-RC桥墩爆炸试验与评估方法研究.docx", gotDocx)
	if err != nil {
		t.Fatalf("SaveAttachment(docx): %v", err)
	}
	if filepath.Dir(p1) != tmpDir || !strings.HasSuffix(p1, "-莫-RC桥墩爆炸试验与评估方法研究.docx") {
		t.Fatalf("unexpected saved path: %s", p1)
	}
	b1, err := os.ReadFile(p1)
	if err != nil || !bytes.Equal(b1, plainDocx) {
		t.Fatalf("saved docx read mismatch")
	}

	p2, err := SaveAttachment(tmpDir, "file", "莫-RC桥墩爆炸试验与评估方法研究.docx", gotDocx)
	if err != nil || p2 == p1 {
		t.Fatalf("collision handling failed: p1=%s p2=%s err=%v", p1, p2, err)
	}

	pImg, err := SaveAttachment(tmpDir, "image", "", gotJpg)
	if err != nil || !strings.HasSuffix(pImg, "-wechat-image.jpg") {
		t.Fatalf("unexpected image path: %s err=%v", pImg, err)
	}
}
