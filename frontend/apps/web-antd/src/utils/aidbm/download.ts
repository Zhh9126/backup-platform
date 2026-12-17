/**
 * 下载 / 复制辅助。
 * 所有下载均基于同源 cookie 会话（<a href="/api/..."> 自动携带 Cookie），不依赖新窗口。
 */

/**
 * 通过同源 URL 下载文件（GET）。服务端返回 Content-Disposition 时 filename 可省略。
 * 示例：downloadByUrl('/api/records/12/download', 'record-12.tar')
 */
export function downloadByUrl(url: string, filename?: string): void {
  if (!url) return;
  const a = document.createElement('a');
  a.href = url;
  if (filename) a.download = filename;
  a.style.display = 'none';
  a.target = '_self';
  document.body.append(a);
  a.click();
  a.remove();
}

/** 把内存里的内容保存为文件（CSV/JSON/文本导出等）。 */
export function downloadBlob(
  content: Blob | string,
  filename: string,
  mime = 'application/octet-stream',
): void {
  const blob = content instanceof Blob ? content : new Blob([content], { type: mime });
  const href = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = href;
  a.download = filename;
  a.style.display = 'none';
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

/** 复制文本到剪贴板（不支持 Clipboard API 时回退 execCommand）。 */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallthrough to legacy fallback
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.append(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}
