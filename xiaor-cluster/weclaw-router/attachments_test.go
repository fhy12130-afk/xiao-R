package router

import (
	"bytes"
	"context"
	"crypto/md5"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/shp-ai/weclaw/internal/ilink"
	"github.com/shp-ai/weclaw/internal/sender"
)

// Exercise the HTTP client and redirect policy without opening a listener.
type fixtureTransport http.HandlerFunc

func (handle fixtureTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	recorder := httptest.NewRecorder()
	handle(recorder, r)
	return recorder.Result(), nil
}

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
	// A malformed first candidate guarantees that this test exercises the fallback.
	const wrongKey = "invalid-key"
	imgCipher, err := ilink.EncryptForCDN(pngBytes, imgKey.Raw)
	if err != nil {
		t.Fatalf("EncryptForCDN img: %v", err)
	}

	const fixtureURL = "https://media.test"
	transport := fixtureTransport(func(w http.ResponseWriter, r *http.Request) {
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
	})
	oldTransport := http.DefaultTransport
	http.DefaultTransport = transport
	t.Cleanup(func() { http.DefaultTransport = oldTransport })

	uploadDir := t.TempDir()
	t.Setenv("WECLAW_UPLOAD_DIR", uploadDir)

	client := ilink.NewClient(&ilink.Credentials{BaseURL: fixtureURL})
	msg := &ilink.WeixinMessage{
		ItemList: []ilink.MessageItem{
			{
				Type: ilink.ItemTypeFile,
				FileItem: &ilink.FileItem{
					FileName: "莫-RC桥墩爆炸试验与评估方法研究.docx",
					MD5:      hex.EncodeToString(fileMD5[:]),
					Media: &ilink.MediaInfo{
						FullURL:     fixtureURL + "/docx",
						AESKey:      fileKey.Base64,
						EncryptType: 1,
					},
				},
			},
			{
				Type: ilink.ItemTypeImage,
				ImageItem: &ilink.ImageItem{
					// First key is wrong; Media.AESKey (raw 16B base64) should succeed via fallback.
					AESKey: wrongKey,
					Media: &ilink.MediaInfo{
						FullURL:     fixtureURL + "/img",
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
				Type:     ilink.ItemTypeText,
				TextItem: &ilink.TextItem{Content: "引用一下"},
				RefMsg: &ilink.RefMessage{
					MessageItem: &ilink.MessageItem{
						Type: ilink.ItemTypeFile,
						FileItem: &ilink.FileItem{
							FileName: "过期文件.pdf",
							Media: &ilink.MediaInfo{
								FullURL:     fixtureURL + "/fail",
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
	msg.ItemList = msg.ItemList[:1]
	msg.ItemList[0].FileItem.MD5 = strings.Repeat("0", 32)
	msg.ItemList[0].FileItem.FileName = "invalid.bin"
	lines = downloadInboundAttachments(context.Background(), msg, client, t.TempDir())
	files, err := filepath.Glob(filepath.Join(uploadDir, "*-invalid.bin"))
	if err != nil || len(files) != 0 || len(lines) != 1 || !strings.Contains(lines[0], "校验失败") {
		t.Fatalf("invalid attachment: files=%v lines=%v err=%v", files, lines, err)
	}
}

func TestContextTokenSurvivesEmptyMessageAndRestart(t *testing.T) {
	home := t.TempDir()
	t.Setenv("HOME", home)
	dir := filepath.Join(home, ".weclaw")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "router-owner.json"), []byte(`{"Account":"paired","User":"owner"}`), 0600); err != nil {
		t.Fatal(err)
	}
	var replies []string
	oldTransport := http.DefaultTransport
	http.DefaultTransport = fixtureTransport(func(w http.ResponseWriter, r *http.Request) {
		var request ilink.SendMessageRequest
		if err := json.NewDecoder(r.Body).Decode(&request); err != nil {
			t.Fatal(err)
		}
		replies = append(replies, request.Msg.ContextToken)
		w.Write([]byte("{}"))
	})
	t.Cleanup(func() { http.DefaultTransport = oldTransport })
	client := ilink.NewClient(&ilink.Credentials{BaseURL: "https://bot.test", ILinkUserID: "paired"})
	r := New(RouterConfig{})
	msg := &ilink.WeixinMessage{FromUserID: "owner", ContextToken: "chat-token",
		ItemList: []ilink.MessageItem{{Type: ilink.ItemTypeText, TextItem: &ilink.TextItem{Content: "/status"}}}}
	r.HandleMessage(msg, "paired", client, sender.New())
	msg.ContextToken = ""
	r.HandleMessage(msg, "paired", client, sender.New())
	if len(replies) != 2 || replies[0] != "chat-token" || replies[1] != "chat-token" {
		t.Fatalf("reply tokens %v", replies)
	}
	if got := New(RouterConfig{}).ReplyToken("paired", "owner"); got != "chat-token" {
		t.Fatalf("persisted token = %q", got)
	}
}
