export type HealthBody = {
  status: "ok";
  service: "frontend";
  version: string;
};

export const FRONTEND_VERSION = "0.1.0";

export function healthBody(): HealthBody {
  return { status: "ok", service: "frontend", version: FRONTEND_VERSION };
}
