import { readFileSync } from "node:fs";

import { expect, test, type Page } from "@playwright/test";

const FIXTURES = "e2e/fixtures";

async function signUp(page: Page) {
  const login = `user${Date.now()}${Math.floor(Math.random() * 1000)}`;
  await page.goto("/");
  await expect(page).toHaveURL(/\/login$/);
  await page.getByRole("tab", { name: "Регистрация" }).click();
  await page.getByLabel("Логин").fill(login);
  await page.getByLabel("Пароль").fill("password123");
  await page.getByRole("button", { name: "Зарегистрироваться" }).click();
  await expect(page.getByRole("button", { name: "Выйти" })).toBeVisible();
}

async function send(page: Page, text: string, files: string[] = []) {
  await page.getByRole("button", { name: "+ Новый запрос" }).click();
  await page.getByLabel("Текст запроса").fill(text);
  if (files.length) await page.getByLabel("Файлы").setInputFiles(files.map((f) => `${FIXTURES}/${f}`));
  await page.getByRole("button", { name: "Отправить" }).click();
}

async function expectDeck(page: Page, slides: number) {
  await expect(page.getByTestId("job-status")).toHaveText("готово", { timeout: 30_000 });
  const images = page.getByRole("img", { name: /^Слайд \d+$/ });
  await expect(images).toHaveCount(slides);
  // картинки действительно загрузились — через BFF у backend, а не из S3
  await expect
    .poll(() => images.evaluateAll((all) => all.every((img) => (img as HTMLImageElement).naturalWidth > 0)))
    .toBe(true);
}

test("сценарий 1: текст → презентация, превью, скачивание, правка и откат", async ({ page }) => {
  await signUp(page);
  await send(page, "Презентация про историю чая на 3 слайда");
  await expectDeck(page, 3);

  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Скачать .pptx" }).first().click();
  const file = await download;
  // файл отдаёт backend через BFF (свой origin), а не S3 по подписанной ссылке
  expect(file.url()).toContain("/api/backend/versions/");
  const saved = readFileSync(await file.path());
  expect(saved.subarray(0, 2).toString()).toBe("PK"); // .pptx — это ZIP

  await page.getByLabel("Текст правки").fill("Добавь заметки к первому слайду");
  await page.getByRole("button", { name: "Изменить" }).click();
  await expectDeck(page, 3);
  await expect(page.getByText("Версия 2 · 3 сл.")).toBeVisible();
  await page.getByRole("button", { name: "Откатить на эту" }).click();
  await expect(page.locator(".versions li").filter({ hasText: "Версия 1" }).getByText("текущая")).toBeVisible();
  await page.screenshot({ path: "test-results/screenshots/scenario-1.png", fullPage: true });
});

test("сценарий 2: загруженный .pptx → новая версия", async ({ page }) => {
  await signUp(page);
  await send(page, "Добавь заметки к первому слайду", ["deck.pptx"]);
  await expectDeck(page, 2);
  await expect(page.getByText("Версия 2 · 2 сл.")).toBeVisible();
  await expect(page.getByText("Версия 1 · 2 сл.")).toBeVisible();
});

test("сценарий 3: документ → презентация по данным", async ({ page }) => {
  await signUp(page);
  await send(page, "Сделай презентацию по документу о выручке на 2 слайда", ["report.pdf"]);
  await expectDeck(page, 2);
  await expect(page.getByLabel("Документы")).toContainText("report.pdf — indexed");
});

test("роутер: только файл → вопрос → ответ", async ({ page }) => {
  await signUp(page);
  await send(page, "", ["report.pdf"]);
  await expect(page.getByTestId("job-status")).toHaveText("нужен ваш ответ");
  await expect(page.locator(".question")).toBeVisible();
});

test("отказ Security Gate: EICAR", async ({ page }) => {
  await signUp(page);
  await send(page, "по документу", ["eicar.pdf"]);
  const alert = page.locator(".error[role=alert]");
  await expect(alert).toContainText("eicar.pdf");
});

test("budget_exceeded: понятная ошибка и продолжение", async ({ page }) => {
  await signUp(page);
  await send(page, "Презентация на 3 слайда #budget");
  await expect(page.getByTestId("job-status")).toHaveText("ошибка", { timeout: 30_000 });
  await expect(page.locator(".error[role=alert]")).toContainText("Исчерпан бюджет запроса");
});

test("пустой запрос и неверный пароль — ошибки без падения", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("Логин").fill("nobody");
  await page.getByLabel("Пароль").fill("wrongpassword");
  await page.getByRole("button", { name: "Войти" }).click();
  await expect(page.locator(".error[role=alert]")).toBeVisible();
  await signUp(page);
  await send(page, "");
  await expect(page.locator(".error[role=alert]")).toBeVisible();
});

test("заголовки безопасности: CSP с nonce, превью грузятся, нарушений CSP нет", async ({ page }) => {
  const violations: string[] = [];
  page.on("console", (message) => {
    if (/Content Security Policy|Refused to/i.test(message.text())) violations.push(message.text());
  });
  const response = await page.goto("/login");
  const headers = response!.headers();
  expect(headers["content-security-policy"]).toMatch(/script-src 'self' 'nonce-[^']+' 'strict-dynamic'/);
  expect(headers["x-frame-options"]).toBe("DENY");
  expect(headers["x-content-type-options"]).toBe("nosniff");
  await signUp(page);
  await send(page, "Презентация про кофе на 2 слайда");
  await expectDeck(page, 2);
  expect(violations).toEqual([]);
});
