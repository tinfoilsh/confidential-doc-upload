package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"testing"

	"github.com/tinfoilsh/confidential-doc-upload/internal/pdftomd"
)

func TestWriteOutputPreservesPageData(t *testing.T) {
	pages := []pdftomd.PageResult{
		{PageNum: 1, Markdown: "A & B\n\"quoted\""},
		{PageNum: 2, IsScanned: true},
	}
	images := [][]byte{{0xff, 0x00}, {0x01, 0x02, 0x03}}
	render := func(index int) ([]byte, error) { return images[index], nil }

	var out bytes.Buffer
	if err := writeOutput(&out, pages, render); err != nil {
		t.Fatal(err)
	}
	const rendered = `{"format":"pdf","pages":[{"page":1,"md_content":"A \u0026 B\n\"quoted\"","is_scanned":false,"image":"/wA="},{"page":2,"md_content":"","is_scanned":true,"image":"AQID"}],"page_count":2}`
	if got := out.String(); got != rendered+"\n" {
		t.Fatalf("rendered output: %s", got)
	}

	out.Reset()
	if err := writeOutput(&out, pages, nil); err != nil {
		t.Fatal(err)
	}
	const extracted = `{"format":"pdf","pages":[{"page":1,"md_content":"A \u0026 B\n\"quoted\"","is_scanned":false},{"page":2,"md_content":"","is_scanned":true}],"page_count":2}`
	if got := out.String(); got != extracted+"\n" {
		t.Fatalf("extracted output: %s", got)
	}
}

func TestWriteOutputStreamsBeforeRenderingAllPages(t *testing.T) {
	const (
		pageCount = 91
		imageSize = 256 << 10
	)
	pages := make([]pdftomd.PageResult, pageCount)
	for i := range pages {
		pages[i].PageNum = i + 1
	}
	reader, writer := io.Pipe()
	reader.Close()
	defer writer.Close()
	rendered := 0
	err := writeOutput(writer, pages, func(index int) ([]byte, error) {
		rendered++
		return make([]byte, imageSize), nil
	})
	if !errors.Is(err, io.ErrClosedPipe) || rendered == pageCount {
		t.Fatalf("rendered %d pages before write failure: %v", rendered, err)
	}
}

func TestWriteOutputRejectsMissingPageImage(t *testing.T) {
	pages := []pdftomd.PageResult{{PageNum: 1}, {PageNum: 2}}
	for _, renderErr := range []error{errors.New("render failed"), nil} {
		var out bytes.Buffer
		err := writeOutput(&out, pages, func(index int) ([]byte, error) {
			if index == 0 {
				return []byte("first page"), nil
			}
			return nil, renderErr
		})
		if err == nil || json.Valid(out.Bytes()) {
			t.Fatalf("missing image produced output %q with error %v", out.Bytes(), err)
		}
	}
}
