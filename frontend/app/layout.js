import "./globals.css";

export const metadata = {
  title: "Tomato AI",
  description: "LLM gateway dashboard",
};

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
