import { LoginForm } from "@/components/LoginForm";

// Страница рендерится на запрос: nonce из CSP (proxy.ts) попадает в её скрипты.
export const dynamic = "force-dynamic";

export default function LoginPage() {
  return <LoginForm />;
}
