//! Quartz page rasterization: never display a recovered file in a WebView PDF
//! plug-in, run document actions, or open its links in another app.
use std::{ffi::c_void, ptr};

const MAX_SIDE: f64 = 1536.0;

#[derive(Clone, Copy)]
#[repr(C)]
struct Point {
    x: f64,
    y: f64,
}

#[derive(Clone, Copy)]
#[repr(C)]
struct Size {
    width: f64,
    height: f64,
}

#[derive(Clone, Copy)]
#[repr(C)]
struct Rect {
    origin: Point,
    size: Size,
}

#[derive(Clone, Copy)]
#[repr(C)]
struct Transform {
    a: f64,
    b: f64,
    c: f64,
    d: f64,
    tx: f64,
    ty: f64,
}

type Ref = *const c_void;

#[link(name = "CoreFoundation", kind = "framework")]
extern "C" {
    fn CFDataCreate(allocator: Ref, bytes: *const u8, length: isize) -> Ref;
    fn CFDataCreateMutable(allocator: Ref, capacity: isize) -> Ref;
    fn CFDataGetBytePtr(data: Ref) -> *const u8;
    fn CFDataGetLength(data: Ref) -> isize;
    fn CFStringCreateWithCString(
        allocator: Ref,
        text: *const std::ffi::c_char,
        encoding: u32,
    ) -> Ref;
    fn CFRelease(object: Ref);
}

#[link(name = "CoreGraphics", kind = "framework")]
extern "C" {
    fn CGDataProviderCreateWithCFData(data: Ref) -> Ref;
    fn CGDataProviderRelease(provider: Ref);
    fn CGPDFDocumentCreateWithProvider(provider: Ref) -> Ref;
    fn CGPDFDocumentRelease(doc: Ref);
    fn CGPDFDocumentIsUnlocked(doc: Ref) -> bool;
    fn CGPDFDocumentGetNumberOfPages(doc: Ref) -> usize;
    fn CGPDFDocumentGetPage(doc: Ref, number: usize) -> Ref;
    fn CGPDFPageGetBoxRect(page: Ref, kind: i32) -> Rect;
    fn CGPDFPageGetRotationAngle(page: Ref) -> i32;
    fn CGPDFPageGetDrawingTransform(
        page: Ref,
        kind: i32,
        bounds: Rect,
        rotate: i32,
        preserve: bool,
    ) -> Transform;
    fn CGColorSpaceCreateDeviceRGB() -> Ref;
    fn CGColorSpaceRelease(color: Ref);
    fn CGBitmapContextCreate(
        data: *mut c_void,
        width: usize,
        height: usize,
        bits: usize,
        row: usize,
        color: Ref,
        bitmap: u32,
    ) -> Ref;
    fn CGBitmapContextCreateImage(ctx: Ref) -> Ref;
    fn CGContextRelease(ctx: Ref);
    fn CGContextSetRGBFillColor(ctx: Ref, red: f64, green: f64, blue: f64, alpha: f64);
    fn CGContextFillRect(ctx: Ref, rect: Rect);
    fn CGContextConcatCTM(ctx: Ref, transform: Transform);
    fn CGContextDrawPDFPage(ctx: Ref, page: Ref);
    fn CGImageRelease(image: Ref);
}

#[link(name = "ImageIO", kind = "framework")]
extern "C" {
    fn CGImageDestinationCreateWithData(data: Ref, kind: Ref, count: usize, options: Ref) -> Ref;
    fn CGImageDestinationAddImage(destination: Ref, image: Ref, properties: Ref);
    fn CGImageDestinationFinalize(destination: Ref) -> bool;
}

struct Owned(Ref, unsafe extern "C" fn(Ref));

impl Owned {
    fn new(raw: Ref, release: unsafe extern "C" fn(Ref)) -> Result<Self, &'static str> {
        if raw.is_null() {
            Err("PDF_UNAVAILABLE")
        } else {
            Ok(Self(raw, release))
        }
    }
}

impl Drop for Owned {
    fn drop(&mut self) {
        // SAFETY: each Owned is constructed from a Create result exactly once.
        unsafe { (self.1)(self.0) };
    }
}

pub struct Page {
    pub png: Vec<u8>,
    pub pages: usize,
}

pub fn render(bytes: &[u8], number: usize) -> Result<Page, &'static str> {
    // SAFETY: Apple CoreFoundation/Quartz C ABI; all Create results are
    // null-checked and stay alive until their borrowed uses are finished.
    // Renderer input is checked, bounded bytes, never a pathname or URL.
    unsafe {
        let data = Owned::new(
            CFDataCreate(ptr::null(), bytes.as_ptr(), bytes.len() as isize),
            CFRelease,
        )?;
        let provider = Owned::new(
            CGDataProviderCreateWithCFData(data.0),
            CGDataProviderRelease,
        )?;
        let doc = Owned::new(
            CGPDFDocumentCreateWithProvider(provider.0),
            CGPDFDocumentRelease,
        )?;
        if !CGPDFDocumentIsUnlocked(doc.0) {
            return Err("PDF_UNAVAILABLE");
        }
        let pages = CGPDFDocumentGetNumberOfPages(doc.0);
        if number == 0 || number > pages {
            return Err("UNKNOWN_RECORD");
        }
        let page = CGPDFDocumentGetPage(doc.0, number); // borrowed from doc
        if page.is_null() {
            return Err("PDF_UNAVAILABLE");
        }
        const CROP: i32 = 1;
        let crop = CGPDFPageGetBoxRect(page, CROP);
        let (mut width, mut height) = (crop.size.width, crop.size.height);
        if CGPDFPageGetRotationAngle(page).rem_euclid(180) == 90 {
            std::mem::swap(&mut width, &mut height);
        }
        if !width.is_finite() || !height.is_finite() || width <= 0.0 || height <= 0.0 {
            return Err("PDF_UNAVAILABLE");
        }
        let scale = MAX_SIDE / width.max(height);
        let w = (width * scale).round().clamp(1.0, MAX_SIDE) as usize;
        let h = (height * scale).round().clamp(1.0, MAX_SIDE) as usize;
        let canvas = Rect {
            origin: Point { x: 0.0, y: 0.0 },
            size: Size {
                width: w as f64,
                height: h as f64,
            },
        };
        let color = Owned::new(CGColorSpaceCreateDeviceRGB(), CGColorSpaceRelease)?;
        // Quartz owns the memory when data is null. RGBA premultiplied last.
        let ctx = Owned::new(
            CGBitmapContextCreate(ptr::null_mut(), w, h, 8, w * 4, color.0, 1),
            CGContextRelease,
        )?;
        CGContextSetRGBFillColor(ctx.0, 1.0, 1.0, 1.0, 1.0);
        CGContextFillRect(ctx.0, canvas);
        CGContextConcatCTM(
            ctx.0,
            CGPDFPageGetDrawingTransform(page, CROP, canvas, 0, true),
        );
        CGContextDrawPDFPage(ctx.0, page);
        let image = Owned::new(CGBitmapContextCreateImage(ctx.0), CGImageRelease)?;
        let out = Owned::new(CFDataCreateMutable(ptr::null(), 0), CFRelease)?;
        let png = Owned::new(
            CFStringCreateWithCString(ptr::null(), c"public.png".as_ptr(), 0x0800_0100),
            CFRelease,
        )?;
        let dst = Owned::new(
            CGImageDestinationCreateWithData(out.0, png.0, 1, ptr::null()),
            CFRelease,
        )?;
        CGImageDestinationAddImage(dst.0, image.0, ptr::null());
        if !CGImageDestinationFinalize(dst.0) {
            return Err("PDF_UNAVAILABLE");
        }
        let length = CFDataGetLength(out.0);
        let pixels = CFDataGetBytePtr(out.0);
        if length <= 0 || length > (16 << 20) || pixels.is_null() {
            return Err("PDF_UNAVAILABLE");
        }
        Ok(Page {
            png: std::slice::from_raw_parts(pixels, length as usize).to_vec(),
            pages,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fmt::Write;

    fn fixture() -> Vec<u8> {
        let mut data = "%PDF-1.4\n".to_string();
        let mut offsets = Vec::new();
        let draw = "0 0 1 rg
50 50 100 100 re f
";
        let stream = format!(
            "<< /Length {} >>
stream
{draw}endstream",
            draw.len()
        );
        for (i, body) in [
            "<< /Type /Catalog /Pages 2 0 R >>",
            "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 350] /Rotate 0 /Contents 4 0 R >>",
            &stream,
        ]
        .iter()
        .enumerate()
        {
            offsets.push(data.len());
            writeln!(data, "{} 0 obj\n{body}\nendobj", i + 1).unwrap();
        }
        let cross = data.len();
        data.push_str("xref\n0 5\n0000000000 65535 f \n");
        for offset in offsets {
            writeln!(data, "{offset:010} 00000 n ").unwrap();
        }
        write!(
            data,
            "trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{cross}\n%%EOF\n"
        )
        .unwrap();
        data.into_bytes()
    }

    #[test]
    fn inert_png_page_has_native_pdf_aspect_and_no_second_page() {
        let pdf = fixture();
        let image = render(&pdf, 1).expect("synthetic page renders through Quartz and ImageIO");
        assert_eq!(image.pages, 1);
        assert_eq!(&image.png[..8], b"\x89PNG\r\n\x1a\n");
        assert_eq!(
            u32::from_be_bytes(image.png[16..20].try_into().unwrap()),
            1536
        );
        assert_eq!(
            u32::from_be_bytes(image.png[20..24].try_into().unwrap()),
            1075
        );
        assert_eq!(render(&pdf, 2).err(), Some("UNKNOWN_RECORD"));
    }
}
