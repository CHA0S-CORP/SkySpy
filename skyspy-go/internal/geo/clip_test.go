package geo

import (
	"encoding/binary"
	"math"
	"os"
	"path/filepath"
	"testing"
)

func approx(a, b float64) bool { return math.Abs(a-b) <= 1e-6 }

func TestClipSegmentToRange(t *testing.T) {
	// Both endpoints inside: untouched.
	d1, b1, d2, b2, ok := clipSegmentToRange(10, 0, 20, 90, 50)
	if !ok || d1 != 10 || b1 != 0 || d2 != 20 || b2 != 90 {
		t.Errorf("inside segment changed: %v %v %v %v %v", d1, b1, d2, b2, ok)
	}

	// From the center due east to 200nm, range 50: ends on the rim, still due east.
	d1, _, d2, b2, ok = clipSegmentToRange(0, 0, 200, 90, 50)
	if !ok || d1 != 0 || !approx(d2, 50) || !approx(b2, 90) {
		t.Errorf("center->east: d1=%v d2=%v b2=%v ok=%v", d1, d2, b2, ok)
	}

	// A west-east line passing 30nm north of the center, endpoints far outside.
	// Endpoints: (-300, 30) and (300, 30) -> the chord is x in [-40, 40].
	far := math.Hypot(300, 30)
	brgW := math.Mod(math.Atan2(-300, 30)*180/math.Pi+360, 360)
	brgE := math.Atan2(300, 30) * 180 / math.Pi
	d1, b1, d2, b2, ok = clipSegmentToRange(far, brgW, far, brgE, 50)
	if !ok {
		t.Fatal("chord through the scope was dropped")
	}
	wantW := math.Mod(math.Atan2(-40, 30)*180/math.Pi+360, 360)
	wantE := math.Atan2(40, 30) * 180 / math.Pi
	if !approx(d1, 50) || !approx(d2, 50) || !approx(b1, wantW) || !approx(b2, wantE) {
		t.Errorf("chord = (%v,%v)-(%v,%v), want (50,%v)-(50,%v)", d1, b1, d2, b2, wantW, wantE)
	}

	// Entirely outside (passes 80nm north): nothing to draw - previously
	// this smeared along the rim.
	far = math.Hypot(300, 80)
	if _, _, _, _, ok = clipSegmentToRange(far, 285, far, 75, 50); ok {
		t.Error("segment outside the range circle should be invisible")
	}
	// Both endpoints outside on the same side.
	if _, _, _, _, ok = clipSegmentToRange(100, 90, 200, 90, 50); ok {
		t.Error("radial segment beyond the rim should be invisible")
	}
	// Degenerate and invalid input.
	if _, _, _, _, ok = clipSegmentToRange(100, 90, 100, 90, 50); ok {
		t.Error("zero-length outside segment should be invisible")
	}
	if _, _, _, _, ok = clipSegmentToRange(1, 0, 2, 0, 0); ok {
		t.Error("zero range should be invisible")
	}
}

// A line that runs straight through the scope must be drawn straight, and a
// line that never enters it must not be drawn at all.
func TestRenderOverlayToRadar_ClipsLines(t *testing.T) {
	const width, height = 80, 40
	// ~1 degree of latitude = 60nm. Line along the equator through the center,
	// from 10 degrees west to 10 degrees east (600nm each side), range 60nm.
	through := &GeoOverlay{Enabled: true, Features: []GeoFeature{{
		Type:   OverlayLine,
		Points: []GeoPoint{{Lat: 0, Lon: -10}, {Lat: 0, Lon: 10}},
	}}}
	points := RenderOverlayToRadar(through, 0, 0, 60, width, height, "c")
	if len(points) == 0 {
		t.Fatal("line through the center was not drawn")
	}
	for _, p := range points {
		if p.Y != height/2 {
			t.Fatalf("east-west line through the center left the center row: %+v", p)
		}
	}

	// Same line shifted 5 degrees (300nm) north: completely out of range.
	outside := &GeoOverlay{Enabled: true, Features: []GeoFeature{{
		Type:   OverlayLine,
		Points: []GeoPoint{{Lat: 5, Lon: -1.2}, {Lat: 5, Lon: 1.2}},
	}}}
	if pts := RenderOverlayToRadar(outside, 0, 0, 60, width, height, "c"); len(pts) != 0 {
		t.Errorf("out-of-range line drew %d points on the rim", len(pts))
	}
}

func polylineRecord(parts []uint32, points [][2]float64) []byte {
	data := make([]byte, 44+len(parts)*4+len(points)*16)
	binary.LittleEndian.PutUint32(data[0:4], uint32(shapePolyLine))
	binary.LittleEndian.PutUint32(data[36:40], uint32(len(parts)))
	binary.LittleEndian.PutUint32(data[40:44], uint32(len(points)))
	off := 44
	for _, p := range parts {
		binary.LittleEndian.PutUint32(data[off:off+4], p)
		off += 4
	}
	for _, pt := range points {
		binary.LittleEndian.PutUint64(data[off:off+8], math.Float64bits(pt[0]))
		binary.LittleEndian.PutUint64(data[off+8:off+16], math.Float64bits(pt[1]))
		off += 16
	}
	return data
}

func TestParsePolyLineParts_SplitsParts(t *testing.T) {
	pts := [][2]float64{{0, 0}, {1, 1}, {2, 2}, {50, 50}, {51, 51}}
	features, err := parsePolyLineParts(polylineRecord([]uint32{0, 3}, pts))
	if err != nil {
		t.Fatal(err)
	}
	if len(features) != 2 {
		t.Fatalf("got %d features, want one per part (2)", len(features))
	}
	if len(features[0].Points) != 3 || len(features[1].Points) != 2 {
		t.Errorf("part sizes = %d, %d; want 3, 2", len(features[0].Points), len(features[1].Points))
	}
	if features[1].Points[0].Lon != 50 || features[1].Points[0].Lat != 50 {
		t.Errorf("second part starts at %+v", features[1].Points[0])
	}
	for _, f := range features {
		if f.Type != OverlayLine {
			t.Errorf("type = %v", f.Type)
		}
	}

	// Single part: unchanged behavior through both entry points.
	single, err := parsePolyLine(polylineRecord([]uint32{0}, pts))
	if err != nil || single == nil || len(single.Points) != 5 {
		t.Errorf("single part: %+v %v", single, err)
	}
	viaRecord, err := parseShapeFeatures(polylineRecord([]uint32{0, 3}, pts), shapePolyLine, shapePolyLine)
	if err != nil || len(viaRecord) != 2 {
		t.Errorf("parseShapeFeatures: %d features, err %v", len(viaRecord), err)
	}
}

func TestParsePolyLineParts_MalformedPartTable(t *testing.T) {
	pts := [][2]float64{{0, 0}, {1, 1}, {2, 2}}
	for name, parts := range map[string][]uint32{
		"not starting at zero": {1, 2},
		"decreasing":           {0, 2, 1},
		"past the points":      {0, 9},
		"negative":             {0, 0xFFFFFFFF},
	} {
		features, err := parsePolyLineParts(polylineRecord(parts, pts))
		if err != nil {
			t.Errorf("%s: unexpected error %v", name, err)
			continue
		}
		if len(features) != 1 || len(features[0].Points) != 3 {
			t.Errorf("%s: want fallback to one 3-point line, got %d features", name, len(features))
		}
	}
}

func TestParseShapeFeatures_NonPolyline(t *testing.T) {
	point := make([]byte, 20)
	binary.LittleEndian.PutUint32(point[0:4], uint32(shapePoint))
	features, err := parseShapeFeatures(point, shapePoint, shapePoint)
	if err != nil || len(features) != 1 || features[0].Type != OverlayPoint {
		t.Errorf("point: %v %v", features, err)
	}
	if features, err := parseShapeFeatures(make([]byte, 4), shapeNull, shapeNull); err != nil || features != nil {
		t.Errorf("null shape: %v %v", features, err)
	}
	if _, err := parseShapeFeatures(make([]byte, 4), 99, 99); err == nil {
		t.Error("unsupported shape should error")
	}
}

func TestParseDBF_ZeroRecordSize(t *testing.T) {
	// Header claiming 4 billion records of size 0: must be rejected, not looped over.
	data := make([]byte, 33)
	binary.LittleEndian.PutUint32(data[4:8], 0xFFFFFFFF)
	binary.LittleEndian.PutUint16(data[8:10], 33)
	binary.LittleEndian.PutUint16(data[10:12], 0)
	data[32] = 0x0D
	path := filepath.Join(t.TempDir(), "bad.dbf")
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := parseDBF(path); err == nil {
		t.Error("expected an error for a zero record size")
	}
}
