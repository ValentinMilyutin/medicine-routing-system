import React from "react";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AdminDocumentWorkshop from "../../src/admin/AdminDocumentWorkshop";
import { listWorkshopJobs } from "../../src/admin/admin-workshop-jobs-api";
import {
  listWorkshopFiles,
  uploadWorkshopFile,
  WorkshopApiError,
} from "../../src/admin/admin-workshop-api";

vi.mock("../../src/admin/admin-workshop-api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../src/admin/admin-workshop-api")>();
  return {
    ...actual,
    listWorkshopFiles: vi.fn(),
    uploadWorkshopFile: vi.fn(),
  };
});

vi.mock("../../src/admin/admin-workshop-jobs-api", () => ({
  listWorkshopJobs: vi.fn(),
  createWorkshopJob: vi.fn(),
  workshopJobResultUrl: vi.fn(),
}));

function uploadedFile(name: string, path = `workshop/${name}`) {
  return { name, path, size: 999, uploadedAt: "2026-01-01T12:00:00.000Z" };
}

async function renderReadyWorkshop() {
  render(<AdminDocumentWorkshop />);
  const input = screen.getByLabelText("Выбрать PDF или DOCX");
  await waitFor(() => expect(input).toBeEnabled());
  return input;
}

describe("закрытая загрузка документов для обработки", () => {
  beforeEach(() => {
    vi.mocked(listWorkshopFiles).mockReset().mockResolvedValue({ files: [], cursor: null });
    vi.mocked(uploadWorkshopFile).mockReset().mockResolvedValue(undefined);
    vi.mocked(listWorkshopJobs).mockReset().mockResolvedValue({ jobs: [], workerConfigured: true });
  });

  it("не загружает при выборе и отправляет только оставленные файлы после подтверждения", async () => {
    const user = userEvent.setup();
    const input = await renderReadyWorkshop();
    const keptPdf = new File(["%PDF-"], "приказ.pdf", { type: "application/pdf" });
    const keptDocx = new File(["word"], "приложение.docx", { type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document" });
    const removed = new File(["%PDF-"], "дубль.pdf", { type: "application/pdf" });
    await user.upload(input, [keptPdf, keptDocx, removed]);
    expect(screen.getAllByText("Ожидает загрузки")).toHaveLength(3);
    expect(uploadWorkshopFile).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Убрать дубль.pdf из списка" }));
    expect(screen.queryByText("дубль.pdf")).not.toBeInTheDocument();

    const storedPdf = uploadedFile(keptPdf.name);
    const storedDocx = uploadedFile(keptDocx.name);
    vi.mocked(listWorkshopFiles).mockResolvedValue({ files: [storedPdf, storedDocx], cursor: null });
    await user.click(screen.getByRole("button", { name: "Загрузить выбранные файлы" }));
    const download = await screen.findByRole("link", { name: "Скачать приказ.pdf" });
    expect(download).toHaveAttribute("href", `/api/admin/document-workshop?file=${encodeURIComponent(storedPdf.path)}`);
    expect(uploadWorkshopFile).toHaveBeenCalledTimes(2);
    expect(uploadWorkshopFile).toHaveBeenNthCalledWith(1, keptPdf);
    expect(uploadWorkshopFile).toHaveBeenNthCalledWith(2, keptDocx);
    expect(screen.getAllByText("Загружен")).toHaveLength(2);
  });

  it("показывает ошибку отдельно и повторно отправляет только незагруженный файл", async () => {
    const user = userEvent.setup();
    const input = await renderReadyWorkshop();
    const ok = new File(["%PDF-"], "готово.pdf", { type: "application/pdf" });
    const retry = new File(["%PDF-"], "повтор.pdf", { type: "application/pdf" });
    vi.mocked(uploadWorkshopFile).mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error("Временный сбой загрузки"));
    await user.upload(input, [ok, retry]);
    const name = "Загрузить выбранные файлы";
    await user.click(screen.getByRole("button", { name }));
    expect(await screen.findByText("Временный сбой загрузки")).toBeInTheDocument();
    expect(screen.getByText("Загружен")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name })).toBeEnabled());
    await user.click(screen.getByRole("button", { name }));
    await waitFor(() => expect(screen.getAllByText("Загружен")).toHaveLength(2));
    expect(uploadWorkshopFile).toHaveBeenCalledTimes(3);
    expect(uploadWorkshopFile).toHaveBeenNthCalledWith(3, retry);
  });

  it("не принимает файлы неверного типа или размера и ограничивает пачку десятью файлами", async () => {
    const input = await renderReadyWorkshop();
    const files = [new File(["text"], "notes.txt"), new File([], "empty.pdf")];
    const large = new File(["%PDF-"], "large.pdf");
    Object.defineProperty(large, "size", { value: 25_000_001 });
    files.push(large, ...Array.from({ length: 11 }, (_, i) => new File(["%PDF-"], `doc-${i}.pdf`)));
    fireEvent.change(input, { target: { files } });
    const warnings = within(screen.getByRole("alert"));
    expect(warnings.getByText(/notes\.txt: допустимы только PDF и DOCX/)).toBeInTheDocument();
    expect(warnings.getByText(/empty\.pdf: файл должен быть непустым/)).toBeInTheDocument();
    expect(warnings.getByText(/large\.pdf: файл должен быть непустым/)).toBeInTheDocument();
    expect(warnings.getByText(/не больше 10 файлов/)).toBeInTheDocument();
    expect(screen.getAllByText("Ожидает загрузки")).toHaveLength(10);
    expect(uploadWorkshopFile).not.toHaveBeenCalled();
  });

  it("показывает отсутствие настройки и не предлагает отправлять файлы", async () => {
    vi.mocked(listWorkshopFiles).mockRejectedValue(new WorkshopApiError("workshop_not_configured"));
    render(<AdminDocumentWorkshop />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Закрытое хранилище не подключено");
    expect(screen.getByLabelText("Выбрать PDF или DOCX")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Загрузить выбранные файлы" })).toBeDisabled();
    expect(uploadWorkshopFile).not.toHaveBeenCalled();
  });

  it("добавляет следующую страницу файлов, не теряя первую", async () => {
    const user = userEvent.setup();
    vi.mocked(listWorkshopFiles)
      .mockResolvedValueOnce({ files: [uploadedFile("первая.pdf")], cursor: "next-page" })
      .mockResolvedValueOnce({ files: [uploadedFile("вторая.docx")], cursor: null });
    render(<AdminDocumentWorkshop />);
    await screen.findByRole("link", { name: "Скачать первая.pdf" });
    await user.click(screen.getByRole("button", { name: "Показать ещё" }));
    await screen.findByRole("link", { name: "Скачать вторая.docx" });
    expect(screen.getByRole("link", { name: "Скачать первая.pdf" })).toBeInTheDocument();
    expect(listWorkshopFiles).toHaveBeenLastCalledWith("next-page");
    expect(screen.queryByRole("button", { name: "Показать ещё" })).not.toBeInTheDocument();
  });
});
