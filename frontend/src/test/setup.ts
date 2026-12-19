import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import { clearUserNames } from "../components/UserName";

afterEach(() => {
  cleanup();
  localStorage.clear();
  clearUserNames();
});
