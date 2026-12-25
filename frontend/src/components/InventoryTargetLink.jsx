import { Link } from "react-router";
import { inventoryPath } from "../utils/url";

export default function InventoryTargetLink({unit}) {
  return (
    <Link to={inventoryPath(unit)} style={{color: "inherit", textDecoration: "underline"}}>
      {unit === "$broadcast" ? "All Pioreactors" : unit}
    </Link>
  );
}
