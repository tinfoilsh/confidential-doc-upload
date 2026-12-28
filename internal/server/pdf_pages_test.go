package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/openai/openai-go/v3"
	"github.com/openai/openai-go/v3/option"
	"github.com/tinfoilsh/tinfoil-go"
)

func TestPDFPageNumbers(t *testing.T) {
	originalParser := parserHTTPClient
	originalClient, originalHealth, originalSince := tinfoilVLM.Load(), vlmHealth.Load(), unhealthySince.Load()
	t.Cleanup(func() {
		parserHTTPClient = originalParser
		tinfoilVLM.Store(originalClient)
		vlmHealth.Store(originalHealth)
		unhealthySince.Store(originalSince)
	})

	const extracted = `{"format":"pdf","page_count":3,"pages":[
		{"page":1,"md_content":"A\n\n---\n\nB"},
		{"page":2,"is_scanned":true},
		{"page":3,"md_content":"Fin"}]}`
	const rendered = `{"page_count":3,"pages":[{"page":1,"image":"QQ=="},{"page":2,"image":"Qg=="},{"page":3,"image":"Qw=="}]}`
	parserHTTPClient = &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		body := extracted
		if r.URL.Path == "/v1/render" {
			body = rendered
		}
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(body))}, nil
	})}
	client := openai.NewClient(option.WithAPIKey("test-key"), option.WithHTTPClient(&http.Client{
		Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			const body = `{"choices":[{"message":{"content":"OCR"}}]}`
			return &http.Response{StatusCode: http.StatusOK, Request: r,
				Header: http.Header{"Content-Type": {"application/json"}},
				Body:   io.NopCloser(strings.NewReader(body))}, nil
		}),
	}))
	tinfoilVLM.Store(&tinfoil.OpenAIClient{Client: &client})

	const numbered = "[PDF page 1 of 3]\n\nA\n\n---\n\nB\n\n---\n\n[PDF page 2 of 3]\n\nOCR\n\n---\n\n[PDF page 3 of 3]\n\nFin"
	const plain = "A\n\n---\n\nB\n\n---\n\nOCR\n\n---\n\nFin"
	for _, tc := range []struct {
		name, mode, format, labels, want string
	}{
		{"text attachment", "text", "md", "", numbered},
		{"explicit labels", "text", "md", "true", numbered},
		{"opt out", "text", "md", "false", plain},
		{"direct conversion", "", "", "", plain},
		{"direct opt in", "text", "", "true", numbered},
		{"other format", "text", "mdx", "", plain},
		{"vision", "vision", "md", "", numbered},
		{"raw", "raw", "md", "", strings.Replace(numbered, "OCR", "", 1)},
		{"images", "images", "md", "", "A\n\n---\n\nB\n\n---\n\n\n\n---\n\nFin"},
		{"vlm", "vlm", "md", "", "[PDF page 1 of 3]\n\nOCR\n\n---\n\n[PDF page 2 of 3]\n\nOCR\n\n---\n\n[PDF page 3 of 3]\n\nOCR"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := uploadRequestWithFormat(t, tc.mode, tc.format)
			if tc.labels != "" {
				req.URL.RawQuery += "&page_labels=" + tc.labels
			}
			rec := httptest.NewRecorder()
			handleConvert(rec, req)
			var result struct {
				Document struct {
					PageCount int          `json:"page_count"`
					Content   string       `json:"md_content"`
					Pages     []PageResult `json:"pages"`
				} `json:"document"`
			}
			if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
				t.Fatal(err)
			}
			doc := result.Document
			if rec.Code != http.StatusOK || doc.PageCount != 3 || doc.Content != tc.want {
				t.Fatalf("unexpected PDF conversion: %s", rec.Body.String())
			}
			if tc.mode == "images" && (len(doc.Pages) != 3 || doc.Pages[1].Page != 2 || doc.Pages[1].Image != "Qg==" || doc.Pages[2].Text != "Fin") {
				t.Fatalf("incorrect page association: %+v", doc.Pages)
			}
		})
	}
}
