import {createRoot} from "react-dom/client";
import {Button} from "../src/components/Button";

createRoot(document.getElementById("buttons")!).render(<Button label="Example" />);
