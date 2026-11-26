import type { Metadata } from "next";
import "./style.css";

export const metadata: Metadata = {
  title: "Loopp Support Desk",
  description:
    "A personal billing support workspace with live chat, voice and policy evidence.",
};
export default function Layout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
