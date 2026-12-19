import {Link} from "react-router-dom";

export function Settings() {
  const pattern = /^[a-z]+\/[0-9]+$/;
  return (
    <form data-pattern={String(pattern)}>
      <Link to="/profile">Profile</Link>
    </form>
  );
}
