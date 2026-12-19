import {Link} from "react-router-dom";

// Every screen of the application shows the bar, so every screen can reach /about.
export function NavBar() {
  return (
    <nav>
      <Link to="/about">Don't miss the about page</Link>
    </nav>
  );
}
