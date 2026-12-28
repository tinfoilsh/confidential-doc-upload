package pdftomd

import (
	"testing"

	"github.com/tinfoilsh/confidential-doc-upload/internal/mupdf"
)

func TestTableTextAtColumnBoundaries(t *testing.T) {
	var segments []mupdf.LineSegment
	for _, x := range []float64{70, 200, 340, 470} {
		segments = append(segments, mupdf.LineSegment{X0: x, X1: x, Y0: 100, Y1: 190})
	}
	for _, y := range []float64{100, 130, 160, 190} {
		segments = append(segments, mupdf.LineSegment{X0: 70, X1: 470, Y0: y, Y1: y, IsHorizontal: 1})
	}
	var block mupdf.TextBlock
	for _, cell := range []struct {
		x, y float64
		text string
	}{
		{75, 120, "File"}, {200, 120, "Priority"}, {340, 120, "Client code"},
		{75, 150, "Example A"}, {200, 150, "1"}, {340.5, 150, "C-123"},
		{75, 180, "Example B"}, {339.9999084472656, 180, "C-234"},
	} {
		var line mupdf.TextLine
		for i, r := range cell.text {
			line.Chars = append(line.Chars, mupdf.TextChar{Rune: r, Origin: [2]float64{cell.x + float64(i)*6, cell.y}})
		}
		block.Lines = append(block.Lines, line)
	}
	page := &mupdf.Page{Blocks: []mupdf.TextBlock{block}}
	tables := DetectTables(page, segments)
	const want = "|File|Priority|Client code|\n|---|---|---|\n|Example A|1|C-123|\n|Example B||C-234|\n"
	if len(tables) != 1 || tables[0].Markdown != want {
		t.Fatalf("got %+v, want:\n%s", tables, want)
	}
}
