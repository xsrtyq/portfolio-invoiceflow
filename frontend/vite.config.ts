import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

const contractVersion = "1.0.0";
const freezeIdentity = "sha256:d8490a9a433da1a6ad795ef3d637412fc5e63378a020e4c90ae727255d119d61";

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
