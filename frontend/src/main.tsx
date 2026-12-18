import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";
import { App } from "./App";
import "./styles.css";
import { enforceStoragePolicy } from "./workspace/storage";
import { applyTheme, storedTheme } from "./workspace/theme";

// Before anything renders: drop non-allowlisted browser storage, then apply the remembered theme (no flash).
enforceStoragePolicy();
applyTheme(storedTheme());

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </StrictMode>,
);
