import type { Metadata, Viewport } from "next";
import { GeistSans } from "geist/font/sans";
import { GeistMono } from "geist/font/mono";
import { GeistSerif } from "geist/font/serif";
import "./globals.css";
import { Motion } from "@/components/shell/motion-config";

export const metadata: Metadata = {
  title: { default: "Noxx", template: "%s · Noxx" },
  description: "Autonomous issue execution with independently verifiable outcomes.",
  robots: { index: false, follow: false },
};

export const viewport: Viewport = { themeColor: "#0b0b0d", colorScheme: "dark light" };

// Applies the saved theme and sidebar preference before first paint. Only the known values are ever read back.
const THEME_SCRIPT = `try{var d=document.documentElement,t=localStorage.getItem("noxx-theme"),s=localStorage.getItem("noxx-sidebar");if(t==="light"||t==="dark")d.dataset.theme=t;if(s==="collapsed"||s==="expanded")d.dataset.sidebar=s}catch(e){}`;

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" data-theme="dark" data-sidebar="expanded" suppressHydrationWarning className={`${GeistSans.variable} ${GeistMono.variable} ${GeistSerif.variable}`}>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_SCRIPT }} />
      </head>
      <body>
        <Motion>{children}</Motion>
      </body>
    </html>
  );
}
