// Vercel build, last step: put the AI Trade Desk page at the site root.
// The Akash app itself is built into dist/Alpha (see "build:vercel" in package.json).
import { copyFileSync, existsSync } from "node:fs";

if (!existsSync("dist/Alpha/index.html")) {
  throw new Error("dist/Alpha/index.html is missing: the Akash app was not built under /Alpha");
}
copyFileSync("desk/index.html", "dist/index.html");
console.log("Root page: desk/index.html -> dist/index.html");
