import { cp, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { generate } from "openapi-typescript-codegen";

const scriptDirectory = dirname(fileURLToPath(import.meta.url));
const frontendDirectory = resolve(scriptDirectory, "..");
const repositoryDirectory = resolve(frontendDirectory, "..");
const contractPath = join(repositoryDirectory, "project", "contracts.md");
const committedOutput = join(frontendDirectory, "src", "api", "generated");

function extractFrozenOpenApi(markdown) {
  const section = markdown.match(/## 1\. OpenAPI 3\.0\.3\s+```yaml\r?\n([\s\S]*?)\r?\n```/);
  if (!section) throw new Error("Frozen OpenAPI YAML block was not found in project/contracts.md");
  return section[1].replace(/\r\n/g, "\n") + "\n";
}

function operationIds(openApi) {
  const ids = [...openApi.matchAll(/^\s+operationId:\s*([A-Za-z][A-Za-z0-9_]*)\s*$/gm)].map((match) => match[1]);
  if (ids.length === 0 || new Set(ids).size !== ids.length) {
    throw new Error("Frozen OpenAPI operationId values are missing or duplicated");
  }
  return ids.sort();
}

async function filesUnder(root) {
  const result = [];
  async function visit(directory) {
    for (const entry of await readdir(directory, { withFileTypes: true })) {
      const path = join(directory, entry.name);
      if (entry.isDirectory()) await visit(path);
      else if (entry.isFile()) result.push(relative(root, path).replaceAll("\\", "/"));
    }
  }
  await visit(root);
  return result.sort();
}

function normalizeLineEndings(bytes) {
  // Latin-1 preserves a distinct character for every byte.
  return bytes.toString("latin1").replaceAll("\r\n", "\n");
}

async function assertSameTree(actual, expected) {
  const [actualFiles, expectedFiles] = await Promise.all([filesUnder(actual), filesUnder(expected)]);
  if (JSON.stringify(actualFiles) !== JSON.stringify(expectedFiles)) {
    throw new Error("Generated API file set differs. Run npm run api:generate and review the result.");
  }
  for (const file of actualFiles) {
    const [left, right] = await Promise.all([readFile(join(actual, file)), readFile(join(expected, file))]);
    if (normalizeLineEndings(left) !== normalizeLineEndings(right)) {
      throw new Error(`Generated API drift detected in ${file}. Run npm run api:generate and review the result.`);
    }
  }
}

async function assertOperations(output, expectedIds) {
  const sources = (await filesUnder(output)).filter((file) => file.endsWith(".ts"));
  const text = (await Promise.all(sources.map((file) => readFile(join(output, file), "utf8")))).join("\n");
  const missing = expectedIds.filter((id) => !new RegExp(`\\b${id}\\s*\\(`).test(text));
  if (missing.length > 0) throw new Error(`Generated client is missing operationId methods: ${missing.join(", ")}`);
}

async function generateInto(output, yamlPath) {
  const previousDirectory = process.cwd();
  process.chdir(dirname(output));
  try {
    await generate({
      input: yamlPath,
      output,
      httpClient: "fetch",
      useOptions: true,
      useUnionTypes: true,
    });
  } finally {
    process.chdir(previousDirectory);
  }
}

const mode = process.argv[2];
if (mode !== "generate" && mode !== "check") {
  throw new Error("Usage: node scripts/generate-api.mjs <generate|check>");
}

const temporaryDirectory = await mkdtemp(join(tmpdir(), "invoiceflow-openapi-"));
try {
  const openApi = extractFrozenOpenApi(await readFile(contractPath, "utf8"));
  const ids = operationIds(openApi);
  const yamlPath = join(temporaryDirectory, "openapi.yaml");
  await writeFile(yamlPath, openApi, "utf8");
  const generated = join(temporaryDirectory, "generated");
  await generateInto(generated, yamlPath);
  // The generator ignores the frozen getHealth operation's root server override.
  const healthFile = join(generated, "services", "HealthService.ts");
  const healthSource = (await readFile(healthFile, "utf8")).replaceAll("\r\n", "\n");
  const healthRequest = "return __request(OpenAPI, {\n            method: 'GET',\n            url: '/health',";
  if (healthSource.split(healthRequest).length !== 2 ||
      !/  \/health:\r?\n    get:[\s\S]*?      servers:\r?\n        - url: \/\r?\n      security: \[\]/.test(openApi)) {
    throw new Error("Frozen health operation or generated request changed; review the root server override.");
  }
  await writeFile(healthFile, healthSource.replace(healthRequest, healthRequest.replace("__request(OpenAPI,", "__request({ ...OpenAPI, BASE: '' },")), "utf8");

  // The fetch template decodes non-JSON bodies as text, including the frozen binary responses.
  const requestFile = join(generated, "core", "request.ts");
  const requestSource = (await readFile(requestFile, "utf8")).replaceAll("\r\n", "\n");
  const textDecoder = [
    "                    return await response.json();",
    "                } else {",
    "                    return await response.text();",
  ].join("\n");
  if (requestSource.split(textDecoder).length !== 2) {
    throw new Error("Generated fetch response decoder changed; review document and CSV Blob handling.");
  }
  const binaryDecoder = [
    "                    return await response.json();",
    "                } else {",
    "                    const mimeType = contentType.split(';', 1)[0].trim().toLowerCase();",
    "                    const binaryTypes = ['application/pdf', 'image/jpeg', 'image/png', 'text/csv'];",
    "                    if (response.ok && binaryTypes.includes(mimeType)) {",
    "                        return await response.blob();",
    "                    }",
    "                    return await response.text();",
  ].join("\n");
  await writeFile(requestFile, requestSource.replace(textDecoder, binaryDecoder), "utf8");
  await assertOperations(generated, ids);

  if (mode === "generate") {
    await rm(committedOutput, { recursive: true, force: true });
    await cp(generated, committedOutput, { recursive: true });
    console.log(`Generated ${ids.length} frozen API operations.`);
  } else {
    try {
      await stat(committedOutput);
    } catch {
      throw new Error("Committed generated API is missing. Run npm run api:generate.");
    }
    await assertSameTree(generated, committedOutput);
    console.log(`Verified ${ids.length} frozen API operations and generated-client drift.`);
  }
} finally {
  await rm(temporaryDirectory, { recursive: true, force: true });
}
