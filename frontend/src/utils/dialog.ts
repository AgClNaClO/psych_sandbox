/**
 * 原生 <dialog> 交互辅助：为不支持 HTML `closedby="any"` 的浏览器补充点击遮罩关闭兜底。
 */
export function isBackdropClick(
  dialog: HTMLDialogElement,
  event: { target: EventTarget | null; clientX: number; clientY: number },
): boolean {
  if (event.target !== dialog) return false;
  const rect = dialog.getBoundingClientRect();
  return (
    event.clientX < rect.left
    || event.clientX > rect.right
    || event.clientY < rect.top
    || event.clientY > rect.bottom
  );
}
