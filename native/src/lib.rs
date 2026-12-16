//! HTTP 上游的 SSE 解帧。只保留尚未结束的帧；终态和用量仍由协议层判断。
use memchr::memchr_iter;
use pyo3::prelude::*;

use pyo3::types::PyString;
use std::borrow::Cow;

fn data<'py>(py: Python<'py>, frame: &[u8]) -> PyResult<Option<Bound<'py, PyString>>> {
    // 常见单行载荷直接借用帧切片，只对多行分配拼接空间。
    let mut out: Option<Cow<'_, [u8]>> = None;
    let mut start = 0;
    for end in memchr_iter(b'\n', frame).chain(std::iter::once(frame.len())) {
        let mut line = &frame[start..end];
        start = end + 1;
        while let Some(rest) = line.strip_prefix(b"\r") {
            line = rest;
        }
        let Some(mut value) = line.strip_prefix(b"data:") else {
            continue;
        };
        while let Some(rest) = value.strip_suffix(b"\r") {
            value = rest;
        }
        let value = value.strip_prefix(b" ").unwrap_or(value);
        match &mut out {
            None => out = Some(Cow::Borrowed(value)),
            Some(payload) => {
                let bytes = payload.to_mut();
                bytes.push(b'\n');
                bytes.extend_from_slice(value);
            }
        }
    }
    let Some(bytes) = out else {
        return Ok(None);
    };
    match PyString::from_bytes(py, &bytes) {
        Ok(text) => Ok(Some(text)),
        Err(err) if err.is_instance_of::<pyo3::exceptions::PyUnicodeDecodeError>(py) => {
            Ok(Some(PyString::new(py, &String::from_utf8_lossy(&bytes))))
        }
        Err(err) => Err(err),
    }
}

#[pyclass(module = "_orchestra_sse_kernel")]
struct SSESplitter {
    pending: Vec<u8>,
}

#[pymethods]
impl SSESplitter {
    #[new]
    fn new() -> Self {
        Self {
            pending: Vec::new(),
        }
    }

    fn feed<'py>(&mut self, chunk: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyString>>> {
        let buf = &mut self.pending;
        let old = buf.len();
        if let Ok(bytes) = chunk.cast::<pyo3::types::PyBytes>() {
            buf.extend_from_slice(bytes.as_bytes());
        } else {
            // 兼容既有 bytearray 和 memoryview 调用方。
            buf.extend(chunk.extract::<Vec<u8>>()?);
        }
        let mut start = 0;
        let mut out = Vec::new();
        // 只扫描新到的 LF；向前看最多三个字节，分隔符跨块时仍能识别。
        for offset in memchr_iter(b'\n', &buf[old..]) {
            let end = old + offset + 1;
            let part = &buf[start..end];
            let Some(frame) = part
                .strip_suffix(b"\n\n")
                .or_else(|| part.strip_suffix(b"\r\n\r\n"))
            else {
                continue;
            };
            if let Some(payload) = data(chunk.py(), frame)? {
                out.push(payload);
            }
            start = end;
        }
        if start != 0 {
            buf.drain(..start);
        }
        Ok(out)
    }

    fn flush<'py>(&mut self, py: Python<'py>) -> PyResult<Vec<Bound<'py, PyString>>> {
        Ok(data(py, &std::mem::take(&mut self.pending))?
            .into_iter()
            .collect())
    }
}

#[pymodule]
fn _orchestra_sse_kernel(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<SSESplitter>()
}
