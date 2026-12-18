// @flow
import React from "react";
import { assert } from "chai";
import sinon from "sinon";
import { shallow } from "enzyme";
import posthog from "posthog-js";

import Header from "./Header";
import { makeUser, makeAnonymousUser } from "../factories/user";

describe("Header component", () => {
  let sandbox, identifyStub;

  beforeEach(() => {
    sandbox = sinon.createSandbox();
    identifyStub = sandbox.stub(posthog, "identify");
    global.SETTINGS = {
      environment: "test",
      posthog_api_host: "https://posthog.example.com",
      posthog_api_token: "phc_test",
    };
  });

  afterEach(() => {
    sandbox.restore();
    delete global.SETTINGS;
  });

  const render = (currentUser) =>
    shallow(
      <Header
        currentUser={currentUser}
        location={null}
        errorPageHeader={false}
        courseTopics={[]}
      />,
    );

  it("identifies the user to PostHog with an xpro-prefixed id", () => {
    const user = makeUser();

    render(user);

    sinon.assert.calledWith(identifyStub, `xpro:${user.id}`, {
      environment: "test",
      user_id: user.id,
    });
  });

  it("does not identify an anonymous user", () => {
    render(makeAnonymousUser());

    sinon.assert.notCalled(identifyStub);
  });

  it("does not identify the user when PostHog is not configured", () => {
    global.SETTINGS.posthog_api_token = "";

    render(makeUser());

    sinon.assert.notCalled(identifyStub);
  });
});
