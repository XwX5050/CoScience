import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { App } from "./app/App";
import { initRuntime } from "./api/runtime";
import { initTheme } from "./stores/theme";
import "./styles/tokens.css";
import "./styles/app.css";

initTheme();
void initRuntime();
ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <App />
    </BrowserRouter>
  </React.StrictMode>,
);
