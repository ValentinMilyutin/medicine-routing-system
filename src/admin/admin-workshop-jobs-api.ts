import type { WorkshopJob, WorkshopJobSpec } from "../documents/workshop-jobs";
import { WorkshopApiError } from "./admin-workshop-api";

const endpoint = "/api/admin/document-jobs";

async function request<T>(options?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(endpoint, { credentials: "same-origin", cache: "no-store", ...options });
  } catch {
    throw new WorkshopApiError("job_request_failed", "Не удалось связаться с сервером заданий.");
  }
  const result = await response.json().catch(() => null);
  if (!response.ok || !result) {
    const code = typeof result?.error === "string" ? result.error : "job_request_failed";
    const message = code === "worker_not_configured" ? "Сервер не настроен для обработки заданий."
      : code === "queue_full" ? "Очередь заполнена. Дождитесь завершения предыдущих заданий."
      : code === "invalid_request" ? "Проверьте выбранные файлы, даты и пары сравнения."
      : code === "unauthorized" ? "Сессия завершена. Войдите в админку снова."
      : code === "database_not_initialized" ? "Таблица заданий ещё не настроена."
      : "Не удалось выполнить запрос к очереди заданий.";
    throw new WorkshopApiError(code, message);
  }
  return result as T;
}

export function listWorkshopJobs(): Promise<{ jobs: WorkshopJob[]; workerConfigured: boolean }> {
  return request();
}

export async function createWorkshopJob(spec: WorkshopJobSpec): Promise<WorkshopJob> {
  const { job } = await request<{ job: WorkshopJob }>({
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(spec),
  });
  return job;
}

export function workshopJobResultUrl(id: string): string {
  return `${endpoint}?${new URLSearchParams({ result: id })}`;
}
