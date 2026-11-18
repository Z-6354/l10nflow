export type RouteRow = { priority: string; model: string; account: string };
export type PoolRoute = {
  priority: number;
  model_ref: string;
  account_refs: string[];
};

export function buildPoolRoutes(rows: RouteRow[]): PoolRoute[] {
  if (rows.length === 0) throw new Error("至少需要一个资源路由");
  const routes: PoolRoute[] = [];
  const priorities = new Set<number>();
  for (const row of rows) {
    const priority = Number(row.priority);
    if (!Number.isInteger(priority) || priority < 1) {
      throw new Error("路由优先级必须是正整数");
    }
    if (!row.model) throw new Error("请选择每个路由的模型");
    if (!row.account) throw new Error("请选择每个路由的账号");
    if (priorities.has(priority)) throw new Error("路由优先级不能重复");
    priorities.add(priority);
    routes.push({
      priority,
      model_ref: row.model,
      account_refs: [row.account],
    });
  }
  return routes.sort((a, b) => a.priority - b.priority);
}
