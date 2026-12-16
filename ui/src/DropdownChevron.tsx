// 选择器共用对称的箭头，避免使用字符时箭头随字体基线偏移。
export function DropdownChevron() {
  return <svg aria-hidden="true" width="14" height="14" viewBox="0 0 16 16"
    fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round">
    <path d="M4 6l4 4 4-4" />
  </svg>;
}
