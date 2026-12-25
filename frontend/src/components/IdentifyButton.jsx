import { useState } from "react";
import Button from "@mui/material/Button";
import FlareIcon from "@mui/icons-material/Flare";
import { textIcon } from "../theme";

export default function IdentifyButton({unit}) {
  const [flashing, setFlashing] = useState(false);

  const identify = () => {
    setFlashing(false);
    requestAnimationFrame(() => setFlashing(true));
    fetch(`/api/workers/${encodeURIComponent(unit)}/blink`, {method: "POST"});
  };

  return (
    <Button className={flashing ? "blinkled" : ""} onClick={identify} onAnimationEnd={() => setFlashing(false)}>
      <FlareIcon fontSize="small" sx={textIcon} /> Identify
    </Button>
  );
}
