function storeId(token: string): string | undefined {
  // Same token format used by the Vercel Blob SDK to resolve the store hostname.
  return /^vercel_blob_rw_([a-z0-9]+)_[a-z0-9_+/=-]+$/i.exec(token)?.[1]?.toLowerCase();
}

export function workshopStorageConfig(): { token: string; hostname: string } | null {
  const token = process.env.WORKSHOP_BLOB_READ_WRITE_TOKEN?.trim() ?? "";
  const archiveToken = process.env.BLOB_READ_WRITE_TOKEN?.trim() ?? "";
  const store = storeId(token);
  if (!store || token === archiveToken || store === storeId(archiveToken)) return null;
  return { token, hostname: `${store}.private.blob.vercel-storage.com` };
}

export function isWorkshopPrivateUrl(value: string, hostname: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "https:" && url.hostname === hostname &&
      !url.username && !url.password && !url.port;
  } catch {
    return false;
  }
}

export function workshopWorkerToken(): string | null {
  const token = process.env.WORKSHOP_WORKER_TOKEN?.trim();
  return token && /^[A-Za-z0-9_-]{32,256}$/.test(token) ? token : null;
}
