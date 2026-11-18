export type Page<T> = { data: T[]; meta: { next_cursor?: unknown } };

export class PageLimitError<T> extends Error {
  items: T[];
  nextCursor: string;
  constructor(items: T[], nextCursor: string, limit: number) {
    super(`已加载 ${items.length} 项，达到自动加载上限 ${limit}，仍有更多数据`);
    this.name = "PageLimitError";
    this.items = items;
    this.nextCursor = nextCursor;
  }
}

export async function collectPages<T>(
  fetchPage: (cursor: string | null) => Promise<Page<T>>,
  limit = 20000,
): Promise<T[]> {
  const items: T[] = [];
  let cursor: string | null = null;
  while (true) {
    const page = await fetchPage(cursor);
    items.push(...page.data);
    const next = page.meta?.next_cursor;
    cursor = typeof next === "string" && next ? next : null;
    if (!cursor) return items;
    if (items.length >= limit) {
      throw new PageLimitError(items, cursor, limit);
    }
  }
}
