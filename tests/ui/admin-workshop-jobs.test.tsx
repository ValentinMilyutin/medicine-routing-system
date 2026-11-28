import React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AdminWorkshopJobs from "../../src/admin/AdminWorkshopJobs";
import { createWorkshopJob, listWorkshopJobs } from "../../src/admin/admin-workshop-jobs-api";
import { workshopPath, type WorkshopFile } from "../../src/documents/workshop-files";
import type { WorkshopJob, WorkshopJobSpec } from "../../src/documents/workshop-jobs";

vi.mock("../../src/admin/admin-workshop-jobs-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../src/admin/admin-workshop-jobs-api")>();
  return { ...actual, listWorkshopJobs: vi.fn(), createWorkshopJob: vi.fn() };
});

const id = "21111111-2222-4333-8444-555555555555";
const moment = "2026-05-22T11:25:00.000Z";
function file(name: string, size = 2000): WorkshopFile {
  const path = workshopPath(id, name);
  if (!path) throw new Error("Invalid test filename");
  return { path, name, size, uploadedAt: moment };
}
const base = file("Базовая редакция.pdf");
const amendment = file("Поправка.docx");
const localSpec: WorkshopJobSpec = {
  documents: [{ path: base.path, kind: "revision", documentDate: null }],
  comparisons: [],
  compareVersions: false,
  recognition: "local",
  maxRequests: 0,
};
const queuedJob: WorkshopJob = { id, createdAt: moment, startedAt: null, finishedAt: null, status: "queued", spec: localSpec, error: null, result: null };

async function select(user: ReturnType<typeof userEvent.setup>, doc: WorkshopFile) {
  await user.selectOptions(screen.getByLabelText("Файл для обработки"), doc.path);
  await user.click(screen.getByRole("button", { name: "Добавить в задание" }));
}

const startLabel = "Запустить обработку";
const ocrLabel = "Распознать сканы и изображения (OCR)";

describe("запуск обработки загруженных файлов", () => {
  beforeEach(() => {
    vi.mocked(listWorkshopJobs).mockReset().mockResolvedValue({ jobs: [], workerConfigured: true });
    vi.mocked(createWorkshopJob).mockReset().mockImplementation(async (spec) => ({ ...queuedJob, spec }));
  });

  afterEach(() => vi.useRealTimers());

  it("для одного файла не включает сравнение и OCR по умолчанию", async () => {
    const user = userEvent.setup();
    render(<AdminWorkshopJobs files={[base, amendment]} />);
    await select(user, base);
    expect(screen.getByRole("checkbox", { name: ocrLabel })).not.toBeChecked();
    expect(screen.queryByText(/OpenAI/)).not.toBeInTheDocument();
    expect(createWorkshopJob).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: startLabel }));
    expect(createWorkshopJob).toHaveBeenCalledExactlyOnceWith(localSpec);
    expect(await screen.findByText("В очереди")).toBeInTheDocument();
    expect(screen.getByText("Задание добавлено в очередь.")).toBeInTheDocument();
  });

  it("передаёт явную пару с поправкой, дату и выбранный предел запросов", async () => {
    const user = userEvent.setup();
    render(<AdminWorkshopJobs files={[base, amendment]} />);
    await select(user, amendment);
    expect(screen.getByRole("checkbox", { name: ocrLabel })).toBeEnabled();
    await select(user, base);
    await user.selectOptions(screen.getByLabelText(`Тип документа ${amendment.name}`), "amendment");
    fireEvent.change(screen.getByLabelText(`Дата для справки ${base.name}`), { target: { value: "2024-07-16" } });
    await user.click(screen.getByText("Уточнить пары вручную"));
    await user.selectOptions(screen.getByLabelText("До", { exact: true }), base.path);
    await user.selectOptions(screen.getByLabelText("После", { exact: true }), amendment.path);
    await user.click(screen.getByRole("button", { name: "Добавить пару" }));
    expect(screen.getByText("Акт с поправками")).toBeInTheDocument();

    await user.click(screen.getByRole("checkbox", { name: ocrLabel }));
    expect(screen.getByText(/внешний OpenAI API/)).toHaveTextContent("Запросы могут расходовать кредиты");
    fireEvent.change(screen.getByRole("spinbutton", { name: "Лимит запросов на задание" }), { target: { value: "0" } });
    expect(screen.getByRole("button", { name: startLabel })).toBeDisabled();
    fireEvent.change(screen.getByRole("spinbutton", { name: "Лимит запросов на задание" }), { target: { value: "3" } });
    await user.click(screen.getByRole("button", { name: startLabel }));
    expect(createWorkshopJob).toHaveBeenCalledExactlyOnceWith({
      documents: [
        { path: amendment.path, kind: "amendment", documentDate: null },
        { path: base.path, kind: "revision", documentDate: "2024-07-16" },
      ],
      comparisons: [{ before: base.path, after: amendment.path, mode: "amendment" }],
      compareVersions: true,
      recognition: "openai",
      maxRequests: 3,
    });
    await waitFor(() => expect(screen.getByRole("checkbox", { name: ocrLabel })).not.toBeChecked());
  });

  it("позволяет явно включить OCR даже для задания только с DOCX", async () => {
    const user = userEvent.setup();
    render(<AdminWorkshopJobs files={[amendment]} />);
    const ocr = screen.getByRole("checkbox", { name: ocrLabel });
    expect(ocr).toBeDisabled();
    await select(user, amendment);
    expect(ocr).toBeEnabled();
    expect(ocr).not.toBeChecked();
    await user.click(ocr);
    expect(screen.getByText(/внешний OpenAI API/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: startLabel }));
    expect(createWorkshopJob).toHaveBeenCalledExactlyOnceWith({
      documents: [{ path: amendment.path, kind: "revision", documentDate: null }],
      comparisons: [],
      compareVersions: false,
      recognition: "openai",
      maxRequests: 5,
    });
    expect(await screen.findByText(/Только восстановление · OCR включено/)).toBeInTheDocument();
  });

  it("для двух файлов отправляет автоматическое сравнение без ручных пар", async () => {
    const user = userEvent.setup();
    render(<AdminWorkshopJobs files={[base, amendment]} />);
    await select(user, amendment);
    await select(user, base);
    expect(screen.getByRole("radio", { name: "Сравнить редакции" })).toBeChecked();
    expect(screen.getByText(/внутри документов, а не по именам файлов/)).toBeInTheDocument();
    expect(screen.getByText("Уточнить пары вручную").closest("details")).not.toHaveAttribute("open");
    const submit = screen.getByRole("button", { name: startLabel });
    expect(submit).toBeEnabled();
    await user.click(submit);
    expect(createWorkshopJob).toHaveBeenCalledExactlyOnceWith({
      documents: [
        { path: amendment.path, kind: "revision", documentDate: null },
        { path: base.path, kind: "revision", documentDate: null },
      ],
      comparisons: [],
      compareVersions: true,
      recognition: "local",
      maxRequests: 0,
    });
    expect(await screen.findByText(/Автоматическое сравнение · Без OCR/)).toBeInTheDocument();
  });

  it("при выборе только восстановления не сравнивает даже уже добавленные пары", async () => {
    const user = userEvent.setup();
    render(<AdminWorkshopJobs files={[base, amendment]} />);
    await select(user, base);
    await select(user, amendment);
    const submit = screen.getByRole("button", { name: startLabel });
    await user.click(screen.getByText("Уточнить пары вручную"));
    await user.selectOptions(screen.getByLabelText("До", { exact: true }), base.path);
    await user.selectOptions(screen.getByLabelText("После", { exact: true }), amendment.path);
    await user.click(screen.getByRole("button", { name: "Добавить пару" }));
    expect(screen.getByText("Уточнить пары вручную (1)")).toBeInTheDocument();

    await user.click(screen.getByRole("radio", { name: "Только восстановление" }));
    expect(screen.queryByText(/Уточнить пары вручную/)).not.toBeInTheDocument();
    expect(submit).toBeEnabled();
    await user.click(submit);
    expect(createWorkshopJob).toHaveBeenCalledExactlyOnceWith({
      documents: [
        { path: base.path, kind: "revision", documentDate: null },
        { path: amendment.path, kind: "revision", documentDate: null },
      ],
      comparisons: [],
      compareVersions: false,
      recognition: "local",
      maxRequests: 0,
    });
  });

  it("объясняет отсутствие настроенного обработчика и запрещает новый запуск", async () => {
    const user = userEvent.setup();
    vi.mocked(listWorkshopJobs).mockResolvedValue({ jobs: [], workerConfigured: false });
    render(<AdminWorkshopJobs files={[base]} moreFiles />);
    await select(user, base);
    expect(await screen.findByRole("alert")).toHaveTextContent("Обработчик не настроен");
    expect(screen.getByText(/Показать ещё/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: startLabel })).toBeDisabled();
    expect(createWorkshopJob).not.toHaveBeenCalled();
  });

  it("показывает превышение суммарного лимита до запуска", async () => {
    const user = userEvent.setup();
    const largeFiles = [file("Первый.pdf", 21_000_000), file("Второй.pdf", 21_000_000), file("Третий.docx", 21_000_000)];
    render(<AdminWorkshopJobs files={largeFiles} />);
    for (const doc of largeFiles) await select(user, doc);
    expect(screen.getByRole("alert")).toHaveTextContent("превышают 60 МБ");
    expect(screen.getByRole("button", { name: startLabel })).toBeDisabled();
  });

  it("обновляет активное задание, останавливается на ручной сверке и даёт ссылку на ZIP", async () => {
    vi.useFakeTimers();
    const running: WorkshopJob = { ...queuedJob, status: "running", startedAt: moment };
    const review: WorkshopJob = {
      ...running, status: "review", finishedAt: moment,
      result: { files: 2, reviewPages: 1, requestsAttempted: 0, sizeBytes: 800 },
    };
    vi.mocked(listWorkshopJobs)
      .mockResolvedValueOnce({ jobs: [queuedJob], workerConfigured: true })
      .mockResolvedValueOnce({ jobs: [running], workerConfigured: true })
      .mockResolvedValueOnce({ jobs: [review], workerConfigured: true });
    await act(async () => { render(<AdminWorkshopJobs files={[base]} />); });
    expect(screen.getByText("В очереди")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByText("Выполняется")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByText("Нужна ручная сверка")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Скачать ZIP с документами и отчётом" })).toHaveAttribute("href", `/api/admin/document-jobs?result=${id}`);
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(listWorkshopJobs).toHaveBeenCalledTimes(3);
  });
});
