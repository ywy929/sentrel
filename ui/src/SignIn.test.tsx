import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { getToken } from "./api/auth";
import { SignIn } from "./SignIn";
import { envelope, mockFetch } from "./testing";

test("signin_tenant_choice_then_success", async () => {
  const user = userEvent.setup();
  const onSignedIn = vi.fn();
  const fetchMock = mockFetch({
    "POST /api/v1/auth/login": (init) => {
      const body = JSON.parse(String(init?.body));
      if (!body.tenant) {
        return {
          status: 400,
          body: envelope("tenant_required", "Choose a tenant", { tenants: ["acme", "globex"] }),
        };
      }
      return { body: { accessToken: "tok-1", expiresIn: 3600, tenant: { id: "t1", slug: body.tenant } } };
    },
  });

  render(<SignIn onSignedIn={onSignedIn} />);
  await user.type(screen.getByLabelText("Email"), "ops@example.com");
  await user.type(screen.getByLabelText("Password"), "hunter2");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  const select = await screen.findByLabelText("Tenant");
  expect(onSignedIn).not.toHaveBeenCalled();
  await user.selectOptions(select, "globex");
  await user.click(screen.getByRole("button", { name: "Sign in" }));

  await waitFor(() => expect(onSignedIn).toHaveBeenCalled());
  expect(getToken()).toBe("tok-1");
  expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
    email: "ops@example.com",
    password: "hunter2",
    tenant: "globex",
  });
});

test("wrong_password_shows_the_message_and_stores_nothing", async () => {
  const user = userEvent.setup();
  mockFetch({
    "POST /api/v1/auth/login": { status: 401, body: envelope("unauthenticated", "Invalid credentials") },
  });
  render(<SignIn onSignedIn={() => {}} />);
  await user.type(screen.getByLabelText("Email"), "ops@example.com");
  await user.type(screen.getByLabelText("Password"), "nope");
  await user.click(screen.getByRole("button", { name: "Sign in" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Invalid credentials");
  expect(getToken()).toBeNull();
});
