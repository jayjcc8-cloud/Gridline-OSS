import "./user-identity.css";

/** Company name first, user code underneath. Falls back to the code when no name was imported. */
export function UserIdentity({code, name}: {code: string; name?: string | null}) {
  const label = name?.trim();
  return <span className="user-identity">
    {label && <span className="user-identity-name" title={label}>{label}</span>}
    <span className={"user-identity-code" + (label ? "" : " user-identity-code-only")} title={code}>{code}</span>
  </span>;
}
