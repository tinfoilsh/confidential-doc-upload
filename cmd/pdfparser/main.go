package main

import (
	"encoding/json"
	"encoding/json/jsontext"
	jsonv2 "encoding/json/v2"
	"flag"
	"fmt"
	"io"
	"os"
	"runtime/debug"

	"github.com/tinfoilsh/confidential-doc-upload/internal/mupdf"
	"github.com/tinfoilsh/confidential-doc-upload/internal/pdftomd"
	"github.com/tinfoilsh/confidential-doc-upload/internal/sandbox"
)

type pageOutput struct {
	Page      int    `json:"page"`
	MDContent string `json:"md_content"`
	IsScanned bool   `json:"is_scanned"`
	Image     []byte `json:"image,omitempty"`
}

type parseOutput struct {
	Format    string               `json:"format"`
	Pages     []pdftomd.PageResult `json:"pages"`
	PageCount int                  `json:"page_count"`
}

func main() {
	// Defense in depth: production invokes pdfparser through sandbox-exec, but
	// direct executions must fail closed too.
	if err := sandbox.ProtectProcess(); err != nil {
		fatal("protect parser process: %v", err)
	}
	if err := sandbox.RestrictParser(); err != nil {
		fatal("install parser sandbox: %v", err)
	}

	render := flag.Bool("render", false, "include page images as base64 PNG")
	dpi := flag.Int("dpi", 100, "DPI for page rendering")
	flag.Parse()

	// GOMEMLIMIT only bounds Go heap allocations, not CGo/MuPDF memory.
	// Combined with the 120s router timeout and process-per-request model,
	// this provides defense in depth against memory exhaustion.
	debug.SetMemoryLimit(512 * 1024 * 1024)

	data, err := io.ReadAll(os.Stdin)
	if err != nil {
		fatal("read stdin: %v", err)
	}
	if len(data) == 0 {
		fatal("empty input")
	}

	doc, err := mupdf.OpenFromBytes(data)
	if err != nil {
		fatal("open document: %v", err)
	}
	defer doc.Close()

	results, err := pdftomd.ConvertDocument(doc)
	if err != nil {
		fatal("convert: %v", err)
	}

	var renderPage func(int) ([]byte, error)
	if *render {
		renderPage = func(index int) ([]byte, error) {
			return doc.RenderPagePNG(index, *dpi)
		}
	}
	if err := writeOutput(os.Stdout, results, renderPage); err != nil {
		fatal("encode output: %v", err)
	}
}

func writeOutput(w io.Writer, results []pdftomd.PageResult, renderPage func(int) ([]byte, error)) error {
	// Render during encoding so the parser never retains a document's worth of
	// PNGs or base64 strings. The broker discards stdout if the parser fails.
	marshalPage := jsonv2.MarshalToFunc(func(enc *jsontext.Encoder, r pdftomd.PageResult) error {
		po := pageOutput{
			Page:      r.PageNum,
			MDContent: r.Markdown,
			IsScanned: r.IsScanned,
		}
		if renderPage != nil {
			png, err := renderPage(r.PageNum - 1)
			if err != nil {
				return err
			}
			if len(png) == 0 {
				return fmt.Errorf("empty page image")
			}
			po.Image = png
		}
		return jsonv2.MarshalEncode(enc, po)
	})

	output := parseOutput{Format: "pdf", Pages: results, PageCount: len(results)}
	enc := jsontext.NewEncoder(w, json.DefaultOptionsV1())
	return jsonv2.MarshalEncode(enc, output, jsonv2.WithMarshalers(marshalPage))
}

func fatal(format string, args ...any) {
	fmt.Fprintf(os.Stderr, "pdfparser: "+format+"\n", args...)
	os.Exit(1)
}
