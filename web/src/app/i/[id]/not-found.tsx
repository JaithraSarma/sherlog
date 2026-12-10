import Link from "next/link";

import { Notice } from "@/components/Notice";

export default function InvestigationNotFound() {
  return (
    <div className="reading">
      <Notice title="No investigation with this id">
        <p>
          The Sherlog API has no investigation at this address. It may belong to another deployment, or the link may
          be cut short. <Link href="/">Go to the investigations list</Link>.
        </p>
      </Notice>
    </div>
  );
}
