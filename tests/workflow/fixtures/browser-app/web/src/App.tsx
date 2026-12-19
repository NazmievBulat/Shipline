import {RouterProvider} from "react-router-dom";
import {NavBar} from "./NavBar";
import {router} from "./router";

export function App() {
  return (
    <>
      <NavBar />
      <RouterProvider router={router} />
    </>
  );
}
