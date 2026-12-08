package router

import (
	"bytes"
	"context"
	"crypto/md5"
	"encoding/base64"
	"encoding/hex"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/shp-ai/weclaw/internal/ilink"
)

func TestDownloadInboundAttachments(t *testing.T) {
	docxBytes := append([]byte{'P', 'K', 0x03, 0x04}, []byte("mock-docx-content-莫琪茗桥墩爆炸试验")...)
	fileKey, err := ilink.GenerateMediaKey()
	if err != nil {
		t.Fatalf("GenerateMediaKey: %v", err)
	}
	fileCipher, err := ilink.EncryptForCDN(docxBytes, fileKey.Raw)
	if err != nil {
		t.Fatalf("EncryptForCDN file: %v", err)
	}
	fileMD5 := md5.Sum(docxBytes)

	pngBytes := append([]byte{0x89, 'P', 'N', 'G', 0x0D, 0x0A, 0x1A, 0x0A}, []byte("mock-png")...)
	imgKey, err := ilink.GenerateMediaKey()
	if err != nil {
		t.Fatalf("GenerateMediaKey img: %v", err)
	}
	wrongKey, err := ilink.GenerateMediaKey()
	if err != nil {
		t.Fatalf("GenerateMediaKey wrong: %v", err)
	}
	imgCipher, err := ilink.EncryptForCDN(pngBytes, imgKey.Raw)
	if err != nil {
		t.Fatalf("EncryptForCDN img: %v", err)
	}

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/docx":
			_, _ = w.Write(fileCipher)
		case "/img":
			_, _ = w.Write(imgCipher)
		case "/fail":
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write([]byte("expired"))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer srv.Close()

	uploadDir := t.TempDir()
	t.Setenv("WECLAW_UPLOAD_DIR", uploadDir)

	client := ilink.NewClient(&ilink.Credentials{BaseURL: srv.URL})
	msg := &ilink.WeixinMessage{
		ItemList: []ilink.MessageItem{
			{
				Type: ilink.ItemTypeFile,
				FileItem: &ilink.FileItem{
					FileName: "莫-RC桥墩爆炸试验与评估方法研究.docx",
					MD5:      hex.EncodeToString(fileMD5[:]),
					Media: &ilink.MediaInfo{
						FullURL:     srv.URL + "/docx",
						AESKey:      fileKey.Base64,
						EncryptType: 1,
					},
				},
			},
			{
				Type: ilink.ItemTypeImage,
				ImageItem: &ilink.ImageItem{
					// First key is wrong; Media.AESKey (raw 16B base64) should succeed via fallback.
					AESKey: wrongKey.Hex,
					Media: &ilink.MediaInfo{
						FullURL:     srv.URL + "/img",
						AESKey:      base64.StdEncoding.EncodeToString(imgKey.Raw),
						EncryptType: 1,
					},
				},
			},
			{
				Type: ilink.ItemTypeVoice,
				VoiceItem: &ilink.VoiceItem{
					Text: "把这份论文发给超算组核对参数",
				},
			},
			{
				Type: ilink.ItemTypeText,
				TextItem: &ilink.TextItem{Content: "引用一下"},
				RefMsg: &ilink.RefMessage{
					MessageItem: &ilink.MessageItem{
						Type: ilink.ItemTypeFile,
						FileItem: &ilink.FileItem{
							FileName: "过期文件.pdf",
							Media: &ilink.MediaInfo{
								FullURL:     srv.URL + "/fail",
								AESKey:      fileKey.Base64,
								EncryptType: 1,
							},
						},
					},
				},
			},
		},
	}

	lines := downloadInboundAttachments(context.Background(), msg, client, t.TempDir())
	if len(lines) != 4 {
		t.Fatalf("got %d lines, want 4: %#v", len(lines), lines)
	}
	if !strings.Contains(lines[0], "[微信收到文件]") || !strings.Contains(lines[0], "莫-RC桥墩爆炸试验与评估方法研究.docx") || !strings.Contains(lines[0], uploadDir) {
		t.Fatalf("unexpected file line: %s", lines[0])
	}
	if !strings.Contains(lines[1], "[微信收到图片]") || !strings.Contains(lines[1], ".png") {
		t.Fatalf("unexpected image line: %s", lines[1])
	}
	if !strings.Contains(lines[2], "[微信收到语音]") || !strings.Contains(lines[2], "把这份论文发给超算组核对参数") {
		t.Fatalf("unexpected voice line: %s", lines[2])
	}
	if !strings.Contains(lines[3], "[引用-微信收到文件但下载失败]") || !strings.Contains(lines[3], "过期文件.pdf") {
		t.Fatalf("unexpected ref fail line: %s", lines[3])
	}

	// Verify saved file contents on disk match original plaintext exactly.
	entries, err := os.ReadDir(uploadDir)
	if err != nil {
		t.Fatalf("ReadDir: %v", err)
	}
	if len(entries) != 2 {
		t.Fatalf("expected 2 saved files, got %d", len(entries))
	}
	var checkedDocx, checkedPng bool
	for _, e := range entries {
		b, err := os.ReadFile(filepath.Join(uploadDir, e.Name()))
		if err != nil {
			t.Fatalf("ReadFile %s: %v", e.Name(), err)
		}
		if strings.HasSuffix(e.Name(), "莫-RC桥墩爆炸试验与评估方法研究.docx") {
			if !bytes.Equal(b, docxBytes) {
				t.Fatalf("saved docx content mismatch")
			}
			checkedDocx = true
		}
		if strings.HasSuffix(e.Name(), ".png") {
			if !bytes.Equal(b, pngBytes) {
				t.Fatalf("saved png content mismatch")
			}
			checkedPng = true
		}
	}
	if !checkedDocx || !checkedPng {
		t.Fatalf("missing saved files: docx=%v png=%v", checkedDocx, checkedPng)
	}
}
