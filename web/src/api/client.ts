import type { components } from "./generated";
import { collectPages } from "../pagination.ts";

export type Identity = components["schemas"]["IdentityView"];
export type Project = components["schemas"]["ProjectView"];
export type Config = components["schemas"]["ConfigView"];
export type EffectiveItem = components["schemas"]["EffectiveItem"];
export type ProjectInput = components["schemas"]["ProjectInput"];
export type Kind = components["schemas"]["ConfigInput"]["kind"];
export type SetupStatus = components["schemas"]["SetupStatus"];
export type NetworkProfile = components["schemas"]["NetworkProfileView"];
export type NetworkProfileInput = components["schemas"]["NetworkProfileInput"];
export type GithubConnection = components["schemas"]["GithubConnectionView"];
export type GithubStatus = components["schemas"]["GithubStatusView"];
export type GithubAuthorize = components["schemas"]["GithubAuthorizeView"];
export type Preflight = components["schemas"]["PreflightView"];
export type Operation = components["schemas"]["OperationView"];
export type Probe = components["schemas"]["ProbeView"];
export type Meta = components["schemas"]["Meta"];

export type PublicFile = {
  id: string;
  kind: string;
  size: number;
  sha256: string;
  url: string;
};
export type PublicRelease = {
  version: string;
  platform: string;
  source_sha: string | null;
  published_at: number;
  files: PublicFile[];
};
export type PublicProject = {
  name: string;
  slug: string;
  upstream_url: string;
  platforms: string[];
  localization_repo_url: string | null;
  current_releases: PublicRelease[];
};
export type UsageStat = components["schemas"]["UsageStatView"];
export type RunView = components["schemas"]["RunView"];
export type RunStep = components["schemas"]["RunStepView"];
export type Release = components["schemas"]["ReleaseView"];
export type Artifact = components["schemas"]["ArtifactView"];
export type Channel = components["schemas"]["ChannelView"];
export type Build = components["schemas"]["BuildView"];
export type Deployment = components["schemas"]["DeploymentView"];
export type Provider = components["schemas"]["ProviderView"];
export type ModelSpec = components["schemas"]["ModelView"];
export type Account = components["schemas"]["AccountView"];
export type Credential = components["schemas"]["CredentialView"];
export type ResourcePool = components["schemas"]["ResourcePoolView"];
export type Health = components["schemas"]["HealthView"];
export type DownloadStat = components["schemas"]["DownloadStatView"];

let csrfToken = "";
let onUnauthorized: (() => void) | undefined;
export function setIdentity(identity: Identity | null) {
  csrfToken = identity?.csrf_token ?? "";
}
export function onSessionExpired(callback: () => void) {
  onUnauthorized = callback;
}

export class ApiError extends Error {
  status: number;
  code: string;
  traceId?: string;
  constructor(status: number, code: string, message: string, traceId?: string) {
    super(message);
    this.status = status;
    this.code = code;
    this.traceId = traceId;
  }
}

type RequestOptions = {
  method?: string;
  body?: unknown;
  revision?: number;
  idempotencyKey?: string;
  signal?: AbortSignal;
};
export async function apiPage<T>(
  path: string,
  options: RequestOptions = {},
): Promise<{ data: T; meta: Meta }> {
  const headers: Record<string, string> = {};
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  if (options.revision !== undefined)
    headers["If-Match"] = `"${options.revision}"`;
  if (options.idempotencyKey)
    headers["Idempotency-Key"] = options.idempotencyKey;
  const response = await fetch(`/api/admin/v1${path}`, {
    method: options.method ?? "GET",
    credentials: "same-origin",
    headers,
    signal: options.signal,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  });
  if (response.status === 204)
    return {
      data: undefined as T,
      meta: { request_id: response.headers.get("X-Request-ID") ?? "" },
    };
  const payload = await response.json();
  if (!response.ok) {
    if (response.status === 401 && path !== "/sessions") onUnauthorized?.();
    throw new ApiError(
      response.status,
      payload.code,
      payload.title ?? "请求失败",
      payload.trace_id,
    );
  }
  return payload;
}
export function apiCursorPage<T>(
  path: string,
  cursor: string | null,
  options: Pick<RequestOptions, "signal"> = {},
): Promise<{ data: T[]; meta: Meta }> {
  const query = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
  return apiPage<T[]>(`${path}${query}`, options);
}

export function apiList<T>(
  path: string,
  options: Pick<RequestOptions, "signal"> = {},
): Promise<T[]> {
  return collectPages((cursor) => apiCursorPage<T>(path, cursor, options));
}

export async function api<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  return (await apiPage<T>(path, options)).data;
}
export async function publicApiPage<T>(
  path: string,
): Promise<{ data: T; meta: Meta }> {
  const response = await fetch(`/api/public/v1${path}`, {
    credentials: "same-origin",
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new ApiError(
      response.status,
      payload.code ?? "NOT_FOUND",
      payload.title ?? "内容不可用",
    );
  }
  return payload as { data: T; meta: Meta };
}
export async function publicApi<T>(path: string): Promise<T> {
  return (await publicApiPage<T>(path)).data;
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError)
    return (
      error.message +
      (error.traceId ? `（跟踪编号 ${error.traceId.slice(0, 8)}）` : "")
    );
  return error instanceof Error ? error.message : "操作失败，请稍后重试";
}
