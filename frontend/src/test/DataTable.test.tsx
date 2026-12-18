import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { DataTable, type Column } from "../components/DataTable";

type Row = { id: string; n: number | null };
const cols: Column<Row>[] = [
  { key: "id", header: "Id", value: (r) => r.id },
  { key: "n", header: "Value", value: (r) => r.n, numeric: true },
];
const rows: Row[] = [{ id: "res-2", n: 3 }, { id: "res-1", n: null }, { id: "res-3", n: 1 }];
const firstColumn = () => screen.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell")[0]!.textContent);

describe("DataTable", () => {
  it("sorts by header and reflects it in aria-sort", async () => {
    render(<DataTable caption="t" columns={cols} rows={rows} rowKey={(r) => r.id} empty="none" />);
    const [idHead, valueHead] = screen.getAllByRole("columnheader");
    expect(idHead!.hasAttribute("aria-sort")).toBe(false);

    await userEvent.click(within(idHead!).getByRole("button"));
    expect(idHead!.getAttribute("aria-sort")).toBe("ascending");
    expect(firstColumn()).toEqual(["res-1", "res-2", "res-3"]);

    await userEvent.click(within(idHead!).getByRole("button"));
    expect(idHead!.getAttribute("aria-sort")).toBe("descending");
    expect(firstColumn()).toEqual(["res-3", "res-2", "res-1"]);

    await userEvent.click(within(valueHead!).getByRole("button"));
    expect(valueHead!.getAttribute("aria-sort")).toBe("ascending");
    expect(idHead!.hasAttribute("aria-sort")).toBe(false);
    expect(firstColumn()).toEqual(["res-3", "res-2", "res-1"]); // unknown value sorts last
    expect(screen.getByText("unknown")).toBeTruthy();
  });

  it("moves between rows with arrow keys and activates with Enter", async () => {
    const onRowActivate = vi.fn();
    render(<DataTable caption="t" columns={cols} rows={rows} rowKey={(r) => r.id} empty="none" onRowActivate={onRowActivate} />);
    const bodyRows = screen.getAllByRole("row").slice(1);
    expect(bodyRows.map((r) => r.tabIndex)).toEqual([0, -1, -1]);
    bodyRows[0]!.focus();
    await userEvent.keyboard("{ArrowDown}");
    expect(document.activeElement).toBe(bodyRows[1]);
    await userEvent.keyboard("{End}");
    expect(document.activeElement).toBe(bodyRows[2]);
    await userEvent.keyboard("{Enter}");
    expect(onRowActivate).toHaveBeenCalledWith(rows[2]);
  });

  it("renders the empty slot instead of a table when there are no rows", () => {
    render(<DataTable caption="t" columns={cols} rows={[]} rowKey={(r) => r.id} empty={<p>Configure a source</p>} />);
    expect(screen.queryByRole("table")).toBeNull();
    expect(screen.getByText("Configure a source")).toBeTruthy();
  });

  it("filters rows and offers to clear a filter that matches nothing", async () => {
    render(<DataTable caption="t" columns={cols} rows={rows} rowKey={(r) => r.id} empty="none" filterLabel="Filter" />);
    await userEvent.type(screen.getByLabelText("Filter"), "res-3");
    expect(firstColumn()).toEqual(["res-3"]);
    await userEvent.clear(screen.getByLabelText("Filter"));
    await userEvent.type(screen.getByLabelText("Filter"), "zzz");
    await userEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    expect(firstColumn()).toHaveLength(3);
  });
});
