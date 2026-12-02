import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const contractVersion = "1.0.0";
const freezeIdentity = "sha256:260df00aabf03cafda6504a6ca60fc3fc7edaa22373bd1316c6818f86137acb5";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    host: "127.0.0.1",
    proxy: { "/api": "http://127.0.0.1:8000", "^/health(?:\\?.*)?$": "http://127.0.0.1:8000" },
  },
  define: {
    "import.meta.env.VITE_INVOICEFLOW_CONTRACT_VERSION": JSON.stringify(contractVersion),
    "import.meta.env.VITE_INVOICEFLOW_FREEZE_IDENTITY": JSON.stringify(freezeIdentity),
  },
});
