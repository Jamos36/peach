import { Link } from "react-router";
import { Page } from "../components/ui";

export function NotFound() {
  return (
    <Page title="Page not found">
      <p>No ARGUS page has this address. <Link to="/">Go to the overview</Link></p>
    </Page>
  );
}
