const webpack = require("webpack");
const path = require("path");
const R = require("ramda");
const BundleTracker = require("webpack-bundle-tracker");
const { config, babelSharedLoader } = require(
  path.resolve("./webpack.config.shared.js"),
);

const hotEntry = (host, port) =>
  `webpack-hot-middleware/client?path=http://${host}:${port}/__webpack_hmr&timeout=20000&reload=true`;

// Every page loads the "style" entry first (see base.html) plus one or more of
// the other entries. If each entry carried its own webpack runtime they would
// all overwrite the same hot-update global and hot updates would be delivered
// to the wrong runtime. Making the other entries depend on "style" gives the
// page a single runtime (and a single hot-reload client) that owns them all.
const RUNTIME_ENTRY = "style";

const insertHotReload = (host, port, entries) =>
  R.mapObjIndexed(
    (entry, name) =>
      name === RUNTIME_ENTRY
        ? [entry, hotEntry(host, port)]
        : { import: entry, dependOn: RUNTIME_ENTRY },
    entries,
  );

const devConfig = Object.assign({}, config, {
  context: __dirname,
  mode: "development",
  devtool: "inline-source-map",
  output: {
    path: path.resolve("./static/bundles/"),
    filename: "[name].js",
  },
  plugins: [
    new webpack.HotModuleReplacementPlugin(),
    new BundleTracker({ filename: "./webpack-stats.json" }),
  ],
  optimization: {
    moduleIds: "named",
    splitChunks: {
      name: "common",
      minChunks: 2,
      automaticNameDelimiter: "-",
      cacheGroups: {
        common: {
          test: /[\\/]node_modules[\\/]/,
          name: "common",
          chunks: "all",
        },
      },
    },
  },
});

devConfig.module.rules = [
  babelSharedLoader,
  ...config.module.rules,
  {
    test: /\.css$|\.scss$/,
    use: [
      { loader: "style-loader" },
      { loader: "css-loader" },
      { loader: "postcss-loader" },
      { loader: "sass-loader" },
    ],
  },
];

const makeDevConfig = (host, port) =>
  Object.assign({}, devConfig, {
    entry: insertHotReload(host, port, devConfig.entry),
  });

module.exports = {
  makeDevConfig,
  devConfig,
};
