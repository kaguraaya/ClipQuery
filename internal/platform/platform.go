// Package platform contains OS integration: process priority / efficiency
// mode, login autostart, opening the browser, tray icon and console handling.
package platform

import (
	"bytes"
	"image"
	"image/color"
	"image/png"
	"math"
)

// TrayActions are callbacks invoked from the tray menu.
type TrayActions struct {
	Open        func()
	TogglePause func() bool // returns new paused state
	IsPaused    func() bool
	Quit        func()
}

// IconPNG renders the app icon (a rounded square with a radar ring) at size.
func IconPNG(size int) []byte {
	img := image.NewNRGBA(image.Rect(0, 0, size, size))
	c := float64(size) / 2
	r := float64(size) * 0.46
	rad := float64(size) * 0.22
	bg1 := color.NRGBA{0x4f, 0x46, 0xe5, 0xff}
	bg2 := color.NRGBA{0x06, 0xb6, 0xd4, 0xff}
	for y := 0; y < size; y++ {
		for x := 0; x < size; x++ {
			fx, fy := float64(x)+0.5, float64(y)+0.5
			// rounded square mask
			dx := math.Max(math.Abs(fx-c)-(r-rad), 0)
			dy := math.Max(math.Abs(fy-c)-(r-rad), 0)
			d := math.Hypot(dx, dy) - rad
			if d > 0.5 {
				continue
			}
			a := 1.0
			if d > -0.5 {
				a = 0.5 - d
			}
			t := (fx + fy) / float64(2*size)
			col := color.NRGBA{
				uint8(float64(bg1.R)*(1-t) + float64(bg2.R)*t),
				uint8(float64(bg1.G)*(1-t) + float64(bg2.G)*t),
				uint8(float64(bg1.B)*(1-t) + float64(bg2.B)*t), 0xff}
			// white ring + dot
			dist := math.Hypot(fx-c, fy-c)
			ring := math.Abs(dist - float64(size)*0.25)
			lw := float64(size) * 0.06
			if ring < lw || dist < float64(size)*0.09 {
				col = color.NRGBA{0xff, 0xff, 0xff, 0xff}
			}
			col.A = uint8(a * 255)
			img.SetNRGBA(x, y, col)
		}
	}
	var buf bytes.Buffer
	png.Encode(&buf, img)
	return buf.Bytes()
}

// IconICO wraps PNG images into an .ico container (PNG-in-ICO, Vista+).
func IconICO() []byte {
	sizes := []int{16, 32, 48}
	var imgs [][]byte
	for _, s := range sizes {
		imgs = append(imgs, IconPNG(s))
	}
	var b bytes.Buffer
	le16 := func(v int) { b.WriteByte(byte(v)); b.WriteByte(byte(v >> 8)) }
	le32 := func(v int) { le16(v & 0xffff); le16(v >> 16) }
	le16(0)
	le16(1)
	le16(len(sizes))
	off := 6 + 16*len(sizes)
	for i, s := range sizes {
		b.WriteByte(byte(s))
		b.WriteByte(byte(s))
		b.WriteByte(0)
		b.WriteByte(0)
		le16(1)
		le16(32)
		le32(len(imgs[i]))
		le32(off)
		off += len(imgs[i])
	}
	for _, im := range imgs {
		b.Write(im)
	}
	return b.Bytes()
}
