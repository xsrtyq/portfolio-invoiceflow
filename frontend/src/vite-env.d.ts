/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_INVOICEFLOW_CONTRACT_VERSION: string;
  readonly VITE_INVOICEFLOW_FREEZE_IDENTITY: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
