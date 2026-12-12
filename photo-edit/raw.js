/* 카메라 RAW 지원 (DNG·CR2·CR3·NEF·ARW·RAF·ORF·RW2 …)
 *
 * 이 모듈은 RAW 파일을 실제로 열 때만 동적으로 불러옵니다(지연 로딩).
 * JPG/PNG/WebP만 쓰는 방문자는 이 파일도, RAW 디코더(libraw.wasm 약 0.8MB)도 받지 않습니다.
 *
 * 동작 순서
 *   1) LibRaw(WASM) 전체 현상 — 센서 데이터를 실제로 디모자이크해 sRGB 8bit로 변환 (워커에서 실행)
 *   2) 브라우저 기본 디코더 (Safari/macOS·iOS는 RAW를 직접 열 수 있음)
 *   3) 파일에 들어 있는 미리보기 JPEG 추출 — 위 두 방법이 실패할 때의 안전망
 *
 * 모든 처리는 기기 안에서만 이루어지고 사진은 어디로도 전송되지 않습니다.
 */

export const RAW_EXTS = ['dng', 'cr2', 'cr3', 'nef', 'arw', 'raf', 'orf', 'rw2'];
const RAW_RE = /\.(dng|cr2|cr3|nef|arw|raf|orf|rw2)$/i;

/** RAW 확장자(또는 RAW MIME)인지 */
export function isRawFile(file) {
  if (!file) return false;
  if (RAW_RE.test(file.name || '')) return true;
  const t = (file.type || '').toLowerCase();
  return /^image\/(x-dng|x-canon|dng|raw)$/.test(t);
}

const STAGE_TEXT = {
  init: 'RAW 디코더를 불러오는 중… (처음 한 번만 내려받습니다)',
  open: 'RAW 파일 정보를 확인하는 중…',
  read: 'RAW 파일 정보를 확인하는 중…',
  process: 'RAW 현상 중… (디모자이크)',
  convert: '화면에 올리는 중…',
  native: '브라우저 기본 디코더로 여는 중…',
  preview: '파일에 들어 있는 미리보기를 꺼내는 중…',
};

function fail(kind, message) {
  const e = new Error(message);
  e.kind = kind;
  return e;
}

const FORMAT_MSG =
  '이 RAW 형식은 브라우저에서 바로 열 수 없습니다.\n카메라 제조사 프로그램이나 Lightroom·Adobe DNG Converter로 DNG(또는 JPG)로 변환한 뒤 다시 열어 주세요.';
const MEM_MSG =
  '파일이 너무 커서 브라우저 메모리가 부족합니다.\nDNG로 변환하거나, 같은 사진의 JPG와 함께 열어 주세요.';

function friendly(err) {
  if (!err) return FORMAT_MSG;
  if (err.kind === 'FORMAT') return FORMAT_MSG;
  if (err.kind === 'MEM') return MEM_MSG;
  return 'RAW 파일을 처리하지 못했습니다.\n' + (err.message || '') + '\n\nDNG 변환 또는 JPG 병행을 권장합니다.';
}

function withTimeout(promise, ms, onTimeout) {
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => { try { onTimeout && onTimeout(); } catch (e) {} reject(fail('TIMEOUT', '시간 초과')); }, ms);
    promise.then(
      (v) => { clearTimeout(t); resolve(v); },
      (e) => { clearTimeout(t); reject(e); }
    );
  });
}

/** LibRaw(WASM) 워커는 한 번 만들면 잠시 재사용한다(두 번째 RAW부터 WASM 재컴파일 없이 빠르게).
 *  90초 동안 다시 쓰지 않으면 메모리를 돌려주기 위해 종료한다. */
let sharedWorker = null;
let workerIdleTimer = 0;
function getWorker() {
  clearTimeout(workerIdleTimer);
  if (sharedWorker) return sharedWorker;
  sharedWorker = new Worker(new URL('./raw-worker.js', import.meta.url), { type: 'module' });
  return sharedWorker;
}
function dropWorker() {
  if (sharedWorker) { try { sharedWorker.terminate(); } catch (e) {} }
  sharedWorker = null;
  clearTimeout(workerIdleTimer);
}
function releaseWorker() {
  clearTimeout(workerIdleTimer);
  workerIdleTimer = setTimeout(dropWorker, 90000);
}

/** LibRaw(WASM) 워커로 전체 현상 */
function decodeWithLibRaw(file, { onProgress, signal } = {}) {
  return new Promise(async (resolve, reject) => {
    let worker;
    try {
      worker = getWorker();
    } catch (e) {
      reject(fail('NOWORKER', 'RAW 디코더 워커를 시작하지 못했습니다'));
      return;
    }
    const id = 'raw' + Math.random().toString(36).slice(2);
    let done = false;
    const timer = setTimeout(() => finish(fail('TIMEOUT', 'RAW 현상이 너무 오래 걸립니다'), null, true), 300000);

    function finish(err, val, hard) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (signal) signal.removeEventListener('abort', onAbort);
      if (hard) dropWorker(); else releaseWorker();
      if (err) reject(err); else resolve(val);
    }
    function onAbort() { finish(fail('ABORT', '취소됨'), null, true); }
    if (signal) {
      if (signal.aborted) { finish(fail('ABORT', '취소됨'), null, true); return; }
      signal.addEventListener('abort', onAbort, { once: true });
    }

    worker.onmessage = (ev) => {
      const d = ev.data || {};
      if (d.id !== id) return;
      if (d.stage) {
        onProgress && onProgress(STAGE_TEXT[d.stage] || 'RAW 현상 중…', d.stage);
        return;
      }
      if (!d.ok) {
        finish(fail(d.kind, d.message));
        return;
      }
      try {
        const canvas = document.createElement('canvas');
        canvas.width = d.width;
        canvas.height = d.height;
        const ctx = canvas.getContext('2d');
        const img = new ImageData(new Uint8ClampedArray(d.rgba), d.width, d.height);
        ctx.putImageData(img, 0, 0);
        finish(null, { canvas, mode: 'libraw', halfSized: !!d.halfSized });
      } catch (e) {
        finish(fail('RENDER', e.message));
      }
    };
    worker.onerror = (e) => finish(fail('WORKER', (e && e.message) || 'RAW 디코더 오류'), null, true);
    worker.onmessageerror = () => finish(fail('WORKER', 'RAW 디코더 메시지 오류'), null, true);

    file.arrayBuffer().then((buf) => {
      if (done) return;
      worker.postMessage({ id, buffer: buf }, [buf]);
    }, (e) => finish(fail('READ', e.message)));
  });
}

/** 브라우저 기본 디코더 (Safari/macOS·iOS 등은 RAW를 직접 열 수 있음) */
async function decodeWithBrowser(file) {
  const make = async () => {
    if (typeof createImageBitmap === 'function') {
      const bmp = await createImageBitmap(file);
      const c = document.createElement('canvas');
      c.width = bmp.width; c.height = bmp.height;
      c.getContext('2d').drawImage(bmp, 0, 0);
      if (bmp.close) bmp.close();
      if (!c.width || !c.height) throw fail('NATIVE', 'empty');
      return c;
    }
    const url = URL.createObjectURL(file);
    try {
      const img = await new Promise((res, rej) => {
        const i = new Image();
        i.onload = () => res(i);
        i.onerror = () => rej(fail('NATIVE', 'decode'));
        i.src = url;
      });
      const c = document.createElement('canvas');
      c.width = img.naturalWidth; c.height = img.naturalHeight;
      c.getContext('2d').drawImage(img, 0, 0);
      return c;
    } finally {
      URL.revokeObjectURL(url);
    }
  };
  return withTimeout(make(), 15000);
}

/* ---------- 미리보기 JPEG 추출 (안전망) ---------- */

function findEoi(u8, from) {
  for (let i = from, n = u8.length - 1; i < n; i++) {
    if (u8[i] === 0xFF && u8[i + 1] === 0xD9) return i;
  }
  return -1;
}

/** 파일 안에서 가장 큰 JPEG 블록 후보들을 뽑는다 (CR2·NEF·ARW·DNG·ORF·RW2·RAF·CR3 공통) */
function jpegCandidates(u8) {
  const out = [];
  const n = u8.length;
  for (let i = 0; i < n - 3; i++) {
    if (u8[i] === 0xFF && u8[i + 1] === 0xD8 && u8[i + 2] === 0xFF) {
      const eoi = findEoi(u8, i + 2);
      if (eoi > 0) {
        const end = eoi + 2;
        if (end - i >= 40960) out.push(u8.subarray(i, end));
        i = eoi + 1;
      }
    }
  }
  out.sort((a, b) => b.length - a.length);
  return out.slice(0, 6);
}

async function decodeWithPreview(file) {
  const buf = await file.arrayBuffer();
  const cands = jpegCandidates(new Uint8Array(buf));
  if (!cands.length) throw fail('PREVIEW', '미리보기를 찾지 못했습니다');
  for (const bytes of cands) {
    try {
      const blob = new Blob([bytes], { type: 'image/jpeg' });
      const c = await decodeWithBrowser(new File([blob], 'preview.jpg', { type: 'image/jpeg' }));
      if (c.width >= 640 && c.height >= 480) return { canvas: c, mode: 'preview' };
    } catch (e) { /* 다음 후보 */ }
  }
  throw fail('PREVIEW', '미리보기를 읽지 못했습니다');
}

/* ---------- 공개 API ---------- */

/**
 * RAW 파일을 열어 캔버스로 돌려준다.
 * @param {File} file
 * @param {{onProgress?:(text:string, stage?:string)=>void, signal?:AbortSignal, order?:string[]}} opts
 * @returns {Promise<{canvas:HTMLCanvasElement, mode:'libraw'|'native'|'preview', note?:string}>}
 */
export async function decodeRawFile(file, opts = {}) {
  if (!file) throw fail('NOFILE', '파일이 없습니다');
  const { onProgress, signal } = opts;
  const order = Array.isArray(opts.order) && opts.order.length
    ? opts.order
    : (() => {
        const q = (typeof location !== 'undefined' && new URLSearchParams(location.search).get('raworder')) || '';
        const list = q.split(',').map((s) => s.trim()).filter((s) => ['libraw', 'native', 'preview'].includes(s));
        return list.length ? list : ['libraw', 'native', 'preview'];
      })();

  const errors = [];
  for (const mode of order) {
    if (signal && signal.aborted) throw fail('ABORT', '취소됨');
    if (mode === 'libraw' && !opts.skipLibRaw) {
      onProgress && onProgress(STAGE_TEXT.init, 'init');
      try {
        const r = await decodeWithLibRaw(file, { onProgress, signal });
        return {
          canvas: r.canvas,
          mode: 'libraw',
          note: r.halfSized
            ? `초대형 RAW라 절반 해상도(${r.canvas.width}×${r.canvas.height})로 현상했습니다.`
            : '',
        };
      } catch (e) {
        if (e && e.kind === 'ABORT') throw e;
        errors.push(e);
      }
    }
    if (mode === 'native') {
      onProgress && onProgress(STAGE_TEXT.native, 'native');
      try {
        const c = await decodeWithBrowser(file);
        return { canvas: c, mode: 'native' };
      } catch (e) {
        if (e && e.kind === 'ABORT') throw e;
        errors.push(e);
      }
    }
    if (mode === 'preview') {
      onProgress && onProgress(STAGE_TEXT.preview, 'preview');
      try {
        const r = await decodeWithPreview(file);
        return {
          canvas: r.canvas,
          mode: 'preview',
          note: `RAW 전체 현상 대신 파일 속 미리보기(${r.canvas.width}×${r.canvas.height})로 열었습니다. 더 정확한 색이 필요하면 DNG로 변환해 다시 열어 주세요.`,
        };
      } catch (e) {
        if (e && e.kind === 'ABORT') throw e;
        errors.push(e);
      }
    }
  }
  const main = errors.find((e) => e && e.kind === 'FORMAT') || errors.find((e) => e && e.kind === 'MEM') || errors[0];
  throw fail(main && main.kind, friendly(main));
}
