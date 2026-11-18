export function formatBytes(value: number): string {
  if (!Number.isFinite(value) || value < 0) return "未知";
  if (value < 1024) return `${value} B`;
  const units = ["KB", "MB", "GB"];
  let size = value / 1024;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(size >= 10 ? 0 : 1)} ${units[unit]}`;
}

export function shortSha(value: string | null | undefined): string {
  return value ? value.slice(0, 12) : "—";
}

export function formatDate(value: number | null | undefined): string {
  if (!value) return "—";
  return new Date(value * 1000).toLocaleDateString("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  });
}

export const kindLabels: Record<string, string> = {
  web_bundle: "Web 前端包",
  language_pack: "语言包",
  installer: "安装包",
};
