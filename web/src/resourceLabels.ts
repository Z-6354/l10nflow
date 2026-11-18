import type { Account, ModelSpec, Provider } from "./api/client";

export function providerLabel(providers: Provider[], identity: string): string {
  return providers.find((row) => row.id === identity)?.name ?? identity;
}

export function accountLabel(providers: Provider[], account: Account): string {
  return `${providerLabel(providers, account.provider_id)} / ${account.label} / ${account.quota_group}`;
}

export function modelLabel(providers: Provider[], model: ModelSpec): string {
  return `${providerLabel(providers, model.provider_id)} / ${model.label}`;
}
