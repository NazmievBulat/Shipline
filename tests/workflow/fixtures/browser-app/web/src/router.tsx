import {createBrowserRouter} from "react-router-dom";
import {Home} from "./pages/Home";
import {Settings} from "./pages/Settings";
import {Profile} from "./pages/Profile";
import {About} from "./pages/About";

export const router = createBrowserRouter([
  {path: "/", element: <Home />},
  {path: "/results/:id", lazy: () => import("./pages/Results")},
  {path: "/settings", element: <Settings />},
  {path: "/profile", element: <Profile />},
  {path: "/about", element: <About />},
]);
