import Link from "next/link";

import { Notice } from "@/components/Notice";

export default function NotFound() {
  return (
    <Notice title="Page not found">
      <p>
        There is nothing at this address. <Link href="/">Go to the investigations list</Link>.
      </p>
    </Notice>
  );
}
